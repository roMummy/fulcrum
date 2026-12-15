"""咕嘎助手 Agent 设备注册与命令队列测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.db import Base
from app.core.tenant_context import tenant_scope
from app.core.tenant_db import open_tenant_session
from app.core.time import now_shanghai
from app.models.entities import Channel, Message, TaskJob, WorkWechatContact
from app.services.guga_agent import service
from app.services.guga_agent.contract import COMMAND_NAMES, COMMAND_RUNNING_TIMEOUT_SECONDS, GugaAgentError


def test_command_timeout_grows_for_large_payloads() -> None:
    small = SimpleNamespace(payload_json=json.dumps({"command": {"params": {}}}))
    assert service._command_timeout_seconds(small) == COMMAND_RUNNING_TIMEOUT_SECONDS

    large = SimpleNamespace(
        payload_json=json.dumps({"__storage__": "file", "payload_size": 140 * 1024 * 1024})
    )
    assert service._command_timeout_seconds(large) > COMMAND_RUNNING_TIMEOUT_SECONDS


@pytest.fixture()
def session_factory(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'guga_agent.db'}")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _channel(db, *, enabled: bool = True) -> Channel:
    channel = Channel(
        bot_id=1,
        name="咕嘎助手",
        channel_type="wechat_gugatool",
        is_enabled=enabled,
        tenant_id=7,
        runtime_info_json=json.dumps({"account_connection": {"account_id": "wxid_self", "state": "verified"}}),
    )
    db.add(channel)
    db.flush()
    return channel


def test_register_is_idempotent_and_blocks_identity_switch(session_factory) -> None:
    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        first = service.register_device(
            db,
            channel,
            {
                "device_id": "device-1",
                "account_id": "wxid_self",
                "profile": {"wxid": "wxid_self", "nickname": "咕咕嘎嘎", "avatar_url": "https://example.com/a.jpg"},
            },
        )
        second = service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})

        assert first["session_id"] == second["session_id"]
        runtime = json.loads(channel.runtime_info_json)
        assert runtime["account_profile"]["name"] == "咕咕嘎嘎"
        assert runtime["account_profile"]["avatar_url"] == "https://example.com/a.jpg"

        with pytest.raises(GugaAgentError) as exc:
            service.register_device(db, channel, {"device_id": "device-2", "account_id": "wxid_self"})
        assert exc.value.code == "identity_mismatch"
        assert exc.value.status == 409


def test_poll_claims_command_and_rejects_expired_session(session_factory) -> None:
    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        registered = service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})
        job = service.enqueue_command(
            db,
            channel,
            command_name="send_text",
            params={"to_wxid": "wxid_peer", "content": "hi"},
            request_id="req-1",
        )
        db.commit()

        commands = service.claim_commands(
            db,
            channel,
            {
                "device_id": "device-1",
                "account_id": "wxid_self",
                "session_id": registered["session_id"],
            },
        )

        assert {
            "request_id": "req-1",
            "command_name": "send_text",
            "params": {"to_wxid": "wxid_peer", "content": "hi"},
        } in commands
        assert job.status == "running"

        # 手机端轮询只带 device_id + session_id，不带 account_id。
        service.enqueue_command(
            db,
            channel,
            command_name="send_text",
            params={"to_wxid": "wxid_peer", "content": "again"},
            request_id="req-2",
        )
        db.commit()
        commands = service.claim_commands(
            db,
            channel,
            {"device_id": "device-1", "session_id": registered["session_id"]},
        )
        assert commands[0]["request_id"] == "req-2"

        with pytest.raises(GugaAgentError) as exc:
            service.claim_commands(
                db,
                channel,
                {"device_id": "device-1", "account_id": "wxid_self", "session_id": "expired"},
            )
        assert exc.value.code == "session_expired"
        assert exc.value.status == 410


def test_command_result_is_idempotent(session_factory) -> None:
    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})
        job = service.enqueue_command(
            db,
            channel,
            command_name="send_text",
            params={"to_wxid": "wxid_peer", "content": "hi"},
            request_id="req-2",
        )
        db.commit()

        first = service.accept_command_result(
            db,
            channel,
            {"device_id": "device-1", "request_id": "req-2", "command_name": "send_text", "ok": True, "result": {"Data": {}}},
        )
        second = service.accept_command_result(
            db,
            channel,
            {"device_id": "device-1", "request_id": "req-2", "command_name": "send_text", "ok": True, "result": {}},
        )
        unknown = service.accept_command_result(
            db,
            channel,
            {"device_id": "device-1", "request_id": "missing", "command_name": "send_text", "ok": True},
        )

        assert first["accepted"] is True and first["deduplicated"] is False
        assert second["deduplicated"] is True
        assert unknown == {"ok": True, "accepted": False, "deduplicated": False}
        assert job.status == "completed"


def test_enqueue_rejects_unknown_command(session_factory) -> None:
    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)

        with pytest.raises(GugaAgentError) as exc:
            service.enqueue_command(db, channel, command_name="unknown_command", params={})
        assert exc.value.code == "unsupported_guga_command"


def test_friend_list_result_persists_friend_contacts(session_factory) -> None:
    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})
        service.enqueue_command(db, channel, command_name="get_friend_list", params={}, request_id="friends-1")
        db.commit()

        result = service.accept_command_result(
            db,
            channel,
            {
                "device_id": "device-1",
                "request_id": "friends-1",
                "command_name": "get_friend_list",
                "ok": True,
                "result": {
                    "Data": {
                        "Count": 4,
                        "Items": [
                            {"Wxid": "wxid_friend_a", "Name": "好友A", "NickName": "昵称A", "Remark": "备注A", "Alias": "a", "HeadImgUrl": "http://wx.qlogo.cn/mmhead/abc/132"},
                            {"Wxid": "wxid_friend_b", "Name": "好友B", "NickName": "", "Remark": "", "Alias": "", "HeadImgUrl": "http://172.16.20.128:19090/api/v1/Tools/DownloadFile?Name=b.jpg"},
                            {"Wxid": "123@chatroom", "Name": "保存的群", "NickName": "", "Remark": "", "Alias": ""},
                            {"Wxid": "notification_messages", "Name": "服务通知", "NickName": "", "Remark": "", "Alias": ""},
                        ],
                    }
                },
            },
        )

        assert result["status"] == "completed"
        contacts = db.scalars(select(WorkWechatContact).order_by(WorkWechatContact.id.asc())).all()
        assert [item.contact_external_id for item in contacts] == ["wxid_friend_a", "wxid_friend_b"]
        assert all(item.contact_kind == "friend" for item in contacts)
        assert contacts[0].display_name == "备注A"
        assert contacts[0].alias == "a"
        # 微信 CDN 的 http 地址升级为 https,后台走 HTTPS 时不会被浏览器拦截。
        assert contacts[0].avatar_url == "https://wx.qlogo.cn/mmhead/abc/132"
        assert contacts[1].name == "好友B"
        # 手机本地内网地址平台/浏览器都访问不到,不写入头像。
        assert contacts[1].avatar_url is None


def test_all_phone_capabilities_are_registered_as_commands() -> None:
    """手机端执行器支持的接口必须在平台白名单里有对应命令。"""

    expected = {
        "send_mini_msg",
        "send_tail",
        "revoke_message",
        "delete_session",
        "get_profile",
        "get_health",
        "get_recent_messages",
        "sync_messages",
        "get_friend_detail",
        "get_system_logs",
        "get_webhook_config",
        "update_webhook_config",
        "get_mini_cloud_classes",
        "get_mini_cloud_hooks",
        "get_mini_cloud_recent",
        "install_mini_cloud_hook",
        "invoke_mini_cloud",
        "clear_mini_cloud_records",
    }
    assert expected <= COMMAND_NAMES


def test_friend_detail_updates_contact_and_drops_loopback_avatar(session_factory) -> None:
    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})
        service.enqueue_command(db, channel, command_name="get_friend_detail", params={"Towxids": "wxid_friend_a"}, request_id="detail-1")
        db.commit()

        service.accept_command_result(
            db,
            channel,
            {
                "device_id": "device-1",
                "request_id": "detail-1",
                "command_name": "get_friend_detail",
                "ok": True,
                "result": {
                    "Data": {
                        "Count": 1,
                        "Items": [
                            {
                                "Wxid": "wxid_friend_a",
                                "Name": "好友A",
                                "NickName": "昵称A",
                                "Remark": "备注A",
                                "Alias": "a",
                                "AvatarDownloadURL": "http://127.0.0.1:19090/api/v1/Tools/DownloadFile?name=a.jpg",
                            }
                        ],
                    }
                },
            },
        )

        contact = db.scalar(select(WorkWechatContact).where(WorkWechatContact.contact_external_id == "wxid_friend_a"))
        assert contact is not None
        assert contact.contact_kind == "friend"
        assert contact.display_name == "备注A"
        # 回环地址服务端访问不到，不应写入头像。
        assert contact.avatar_url is None


def test_profile_result_updates_account_profile(session_factory) -> None:
    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})
        service.enqueue_command(db, channel, command_name="get_profile", params={}, request_id="profile-1")
        db.commit()

        service.accept_command_result(
            db,
            channel,
            {
                "device_id": "device-1",
                "request_id": "profile-1",
                "command_name": "get_profile",
                "ok": True,
                "result": {
                    "Data": {
                        "Wxid": "wxid_self",
                        "NickName": "咕咕嘎嘎",
                        "HeadImgUrl": "https://example.com/self.jpg",
                    }
                },
            },
        )

        runtime = json.loads(channel.runtime_info_json)
        assert runtime["account_profile"]["name"] == "咕咕嘎嘎"
        assert runtime["account_profile"]["avatar_url"] == "https://example.com/self.jpg"


def test_member_join_forces_roster_refresh_even_with_cached_group(session_factory, monkeypatch) -> None:
    """新人入群时缓存里的旧名册没有此人头像，必须重新拉取群名册。"""

    from app.services import wechat_gugatool_directory as directory

    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})
        directory.clear_cache()
        directory.cache_group(int(channel.id), "123@chatroom", title="测试群", members={"wxid_old": {"name": "旧成员"}})
        captured = []
        message_type = ["group_member_join"]

        def fake_ingest(*args, **kwargs):
            return {"normalized": {
                "conversation": {"chat_type": "group", "external_id": "123@chatroom"},
                "message": {"message_type": message_type[0]},
            }, "deduplicated": False}

        monkeypatch.setattr("app.services.channel_events.ingest_inbound_event", fake_ingest)
        monkeypatch.setattr(service, "enqueue_command", lambda *args, **kwargs: captured.append(kwargs))
        service.ingest_event(db, channel, {"device_id": "device-1", "event_name": "message.received", "body": {"id": "join-1"}})
        assert len(captured) == 1
        assert captured[0]["command_name"] == "get_chatroom_info"
        assert captured[0]["params"] == {"chatroom_wxid": "123@chatroom"}
        assert directory.group_refresh_pending(int(channel.id), "123@chatroom") is True

        # 普通群消息仍然沿用缓存，不额外拉名册。
        captured.clear()
        message_type[0] = "text"
        directory.clear_cache()
        directory.cache_group(int(channel.id), "123@chatroom", title="测试群", members={"wxid_old": {"name": "旧成员"}})
        service.ingest_event(db, channel, {"device_id": "device-1", "event_name": "message.received", "body": {"id": "msg-1"}})
        assert captured == []
        directory.clear_cache()


def test_group_member_join_enqueues_roster_refresh_before_dispatch(session_factory) -> None:
    """入群事件在同一个入站事务里下发名册刷新，欢迎任务不会抢在头像同步前发送。"""

    from app.services import channel_events
    from app.services import wechat_gugatool_directory as directory

    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        db.commit()
        directory.clear_cache()
        result = channel_events.ingest_inbound_event(db, channel, {
            "id": "join-100", "kind": "incoming",
            "fromUser": "123@chatroom", "toUser": "wxid_self", "realChatUser": "wxid_new",
            "messageType": 1, "eventName": "group_member_join", "memberID": "wxid_new",
            "memberNickName": "新人", "content": "新人 加入了群聊",
            "createTime": int(now_shanghai().timestamp()), "localMessageID": 1, "serverMessageID": 2,
        })
        assert result["normalized"]["message"]["message_type"] == "group_member_join"
        payloads = [json.loads(job.payload_json) for job in db.scalars(select(TaskJob)).all()]
        assert any(
            item.get("command", {}).get("command_name") == "get_chatroom_info"
            and item["command"].get("params") == {"chatroom_wxid": "123@chatroom"}
            for item in payloads
        )
        assert directory.group_refresh_pending(int(channel.id), "123@chatroom") is True
        directory.clear_cache()


def test_sysmsg_join_without_event_name_still_refreshes_roster(session_factory) -> None:
    """手机只用 10002 系统消息报告入群时也要拉名册，否则欢迎卡片拿不到新人头像。"""

    from app.services import channel_events
    from app.services import wechat_gugatool_directory as directory

    xml = (
        '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template type="tmpl_type_profile">'
        '<template>"$names$"加入了群聊</template><link_list>'
        '<link name="names" type="link_profile"><memberlist><member>'
        '<username>wxid_new</username><nickname>新人</nickname>'
        '</member></memberlist></link></link_list></content_template></sysmsgtemplate></sysmsg>'
    )
    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        db.commit()
        directory.clear_cache()
        result = channel_events.ingest_inbound_event(db, channel, {
            "id": "join-sysmsg-1", "kind": "incoming",
            "fromUser": "123@chatroom", "toUser": "wxid_self",
            "messageType": 10002, "content": f"123@chatroom:\n{xml}",
            "createTime": int(now_shanghai().timestamp()), "localMessageID": 3, "serverMessageID": 4,
        })
        assert result["normalized"]["message"]["message_type"] == "system"
        assert result["normalized"]["details"]["member_change"]["change_type"] == "join"
        payloads = [json.loads(job.payload_json) for job in db.scalars(select(TaskJob)).all()]
        assert any(
            item.get("command", {}).get("command_name") == "get_chatroom_info"
            and item["command"].get("params") == {"chatroom_wxid": "123@chatroom"}
            for item in payloads
        )
        # 名册是旧快照，还要按 wxid 查一次成员详情，欢迎卡片才能拿到头像。
        assert any(
            item.get("command", {}).get("command_name") == "get_chatroom_member_detail"
            and item["command"].get("params") == {"chatroom_wxid": "123@chatroom", "member_wxid": "wxid_new"}
            for item in payloads
        )
        assert directory.group_refresh_pending(int(channel.id), "123@chatroom") is True
        directory.clear_cache()


def test_sync_messages_result_ingests_history(session_factory) -> None:
    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})
        service.enqueue_command(db, channel, command_name="sync_messages", params={"Limit": 10}, request_id="sync-1")
        db.commit()

        service.accept_command_result(
            db,
            channel,
            {
                "device_id": "device-1",
                "request_id": "sync-1",
                "command_name": "sync_messages",
                "ok": True,
                "result": {
                    "Data": {
                        "Count": 1,
                        "Items": [
                            {
                                "id": "hist-1",
                                "kind": "incoming",
                                "fromUser": "wxid_peer",
                                "toUser": "wxid_self",
                                "messageType": 1,
                                "content": "历史消息",
                                "createTime": 1700000000,
                                "isHistory": True,
                                "localMessageID": 1,
                                "serverMessageID": 2,
                            }
                        ],
                    }
                },
            },
        )

        messages = db.scalars(select(Message)).all()
        assert [item.external_message_id for item in messages] == ["hist-1"]


def test_send_result_keeps_native_ids_so_the_reply_can_be_quoted(session_factory) -> None:
    """手机发送成功后回报的本地/服务端编号要留在消息上,后续引用机器人自己的回复才有编号可用。"""

    from app.models.entities import Conversation

    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})
        conversation = Conversation(bot_id=1, channel_id=channel.id, channel_type="wechat_gugatool", external_id="wxid_peer", chat_type="direct", tenant_id=7)
        db.add(conversation)
        db.flush()
        message = Message(tenant_id=7, conversation_id=conversation.id, direction="out", content="收到", message_type="text", status="queued", external_status="pending", raw_request_json=json.dumps({"request_id": "req-quote"}))
        db.add(message)
        service.enqueue_command(db, channel, command_name="send_text", params={"to_wxid": "wxid_peer", "content": "收到"}, request_id="req-quote", conversation_id=int(conversation.id))
        db.commit()

        service.accept_command_result(
            db,
            channel,
            {"device_id": "device-1", "request_id": "req-quote", "command_name": "send_text", "ok": True, "result": {"Data": {"LocalId": 1097, "MsgSvrId": 2773629253319918141}}},
        )

        assert message.status == "sent"
        assert message.external_message_id == "2773629253319918141"
        assert json.loads(message.raw_request_json)["native_ids"] == {"local": 1097, "server": 2773629253319918141}


def test_touch_agent_keeps_polling_device_online_between_state_heartbeats(session_factory) -> None:
    """手机只 poll 不报 /state 时,轮询也要刷新在线时间,否则后台会误判“手机端未连接”。"""

    from app.services.guga_agent.access import account_info

    with tenant_scope(7), open_tenant_session(session_factory) as db:
        channel = _channel(db)
        service.register_device(db, channel, {"device_id": "device-1", "account_id": "wxid_self"})
        runtime = json.loads(channel.runtime_info_json)
        runtime["guga_agent"]["last_seen_at"] = "2026-01-01T00:00:00+08:00"
        channel.runtime_info_json = json.dumps(runtime)
        db.commit()
        assert account_info(channel)["online"] is False

        assert service.touch_agent(db, channel) is True

        assert account_info(channel)["online"] is True
        assert service.touch_agent(db, channel) is False  # 30 秒内重复请求不重复写库

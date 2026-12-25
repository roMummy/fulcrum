"""咕嘎助手（wechat_gugatool）好友申请与入群邀请收件箱渠道适配测试。"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import timedelta
from unittest.mock import patch

os.environ.setdefault("LOG_DIR", tempfile.mkdtemp(prefix="gugatool-inbox-logs-"))

import pytest
from sqlalchemy import select

from app.core.tenant_context import tenant_scope
from app.core.time import now_shanghai
from app.models.entities import AuditLog, Channel, IpadFriendRequest, Message, TaskJob, WebridgeGroupInvitation
from app.services import channel_events
from app.services.guga_agent import service as guga_service
from app.services.guga_agent.contract import JOB_TYPE as GUGA_JOB_TYPE
from app.services.wechat_webridge import friend_requests, group_invitations, wakeup
from tests.test_ai_chat import _session
from tests.test_ai_dispatch import _seed
from test_provider_node_pages import _login, provider_page_context  # noqa: F401

OWNER = "wxid_guga_owner"
DEVICE = "dev_guga_1"
SESSION = "sess_guga_1"
INVITE_URL = "https://support.weixin.qq.com/cgi-bin/mmsupport-bin/addchatroombyinvite?ticket=GUGA_SECRET_TICKET"
CAPS = ["send_text", "accept_friend_request", "get_group_invitation", "accept_group_invitation", "get_friend_list"]


def _runtime(*, account_id: str = OWNER, online: bool = True, caps: list[str] | None = None) -> str:
    return json.dumps(
        {
            "guga_agent": {
                "device_id": DEVICE,
                "session_id": SESSION,
                "account_id": account_id,
                "online": online,
                "last_seen_at": now_shanghai().isoformat(),
                "capabilities": CAPS if caps is None else caps,
            }
        }
    )


def _identity() -> dict[str, str]:
    return {"device_id": DEVICE, "account_id": OWNER, "session_id": SESSION}


def _guga_channel(db, channel: Channel, *, caps: list[str] | None = None, online: bool = True) -> Channel:
    channel.channel_type = "wechat_gugatool"
    channel.is_enabled = True
    channel.runtime_info_json = _runtime(caps=caps, online=online)
    db.commit()
    return channel


def _invite_item(message_id: str = "7890123456789012345", **over) -> dict:
    item = {
        "id": message_id,
        "messageType": 49,
        "fromUser": "wxid_guga_inviter",
        "toUser": OWNER,
        "memberNickName": "老王",
        "createTime": int(now_shanghai().timestamp()),
        "localMessageID": 1001,
        "serverMessageID": 2001,
        "content": (
            "<msg><appmsg><title>邀请你加入群聊</title>"
            "<des>老王邀请你加入咕嘎测试群</des><type>5</type>"
            f"<url>{INVITE_URL}</url></appmsg></msg>"
        ),
    }
    item.update(over)
    return item


def _friend_request_envelope(ticket: str = "GUGA_TICKET_1", encrypt_username: str = "ENC_GUGA_1") -> dict:
    xml = (
        f'<msg fromusername="wxid_applicant_guga" fromnickname="小明" '
        f'encryptusername="{encrypt_username}" ticket="{ticket}" scene="17" />'
    )
    return {
        "event_id": "evt_guga_fr_1",
        "event_name": "message.received",
        "device_id": DEVICE,
        "account_id": OWNER,
        "body": {
            "id": "msg_fr_1",
            "messageType": 37,
            "fromUser": "wxid_applicant_guga",
            "fromNickName": "小明",
            "toUser": OWNER,
            "content": f"wxid_applicant_guga:\n{xml}",
            "createTime": int(now_shanghai().timestamp()),
        },
    }


@pytest.fixture()
def env():
    db = _session()
    channel = _guga_channel(db, _seed(db))
    with tenant_scope(channel.tenant_id):
        yield db, channel


@pytest.fixture()
def woken():
    calls: list[tuple[int, float]] = []
    with patch.object(wakeup, "notify", lambda channel_id, delay=0.0: calls.append((channel_id, delay))):
        yield calls


# ---------- 1. 入群邀请：入站捕获、脱敏、收件箱/内联卡片与同意加群 ----------

def test_guga_invitation_capture_dedup_and_no_secret_stored(env) -> None:
    db, channel = env
    result = channel_events.ingest_inbound_event(db, channel, _invite_item())
    assert result["ok"] is True
    rows = db.scalars(select(WebridgeGroupInvitation)).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.channel_id == channel.id
    assert row.owner_account_id == OWNER
    assert row.message_id == "7890123456789012345"
    assert row.inviter_external_id == "wxid_guga_inviter"
    assert row.inviter_name == "老王"
    assert row.card_title == "邀请你加入群聊"
    assert "咕嘎测试群" in row.card_desc
    assert row.status == "pending"
    dump = json.dumps({c.name: str(getattr(row, c.name)) for c in WebridgeGroupInvitation.__table__.columns}, ensure_ascii=False)
    assert "GUGA_SECRET_TICKET" not in dump
    assert "addchatroombyinvite" not in dump

    # 重复投递（相同 message_id）幂等
    channel_events.ingest_inbound_event(db, channel, _invite_item(event_id="evt_dup_guga"))
    assert len(db.scalars(select(WebridgeGroupInvitation)).all()) == 1

    # 群聊 / 非邀请 URL / 自发消息都忽略
    channel_events.ingest_inbound_event(db, channel, _invite_item("7890123456789012346", fromUser="10002@chatroom"))
    channel_events.ingest_inbound_event(db, channel, _invite_item("7890123456789012347", content="<msg><appmsg><title>x</title><type>5</type><url>https://evil.example.com/addchatroombyinvite?ticket=a</url></appmsg></msg>"))
    channel_events.ingest_inbound_event(db, channel, _invite_item("7890123456789012348", fromUser=OWNER))
    assert len(db.scalars(select(WebridgeGroupInvitation)).all()) == 1

    # 私聊消息仍按普通 link 入库，消息中心内联卡片使用咕嘎助手操作 URL
    msg = db.scalar(select(Message).where(Message.external_message_id == "7890123456789012345"))
    assert msg is not None
    cards = group_invitations.lookup_for_messages(db, channel, [msg], can_edit=True)
    card = cards[int(msg.id)]
    assert card["linked"] is True
    assert card["accept_url"] == f"/channels/{channel.id}/wechat-gugatool/invitations/{row.id}/accept"
    assert card["query_url"] == f"/channels/{channel.id}/wechat-gugatool/invitations/{row.id}/query"
    assert "GUGA_SECRET_TICKET" not in json.dumps(card, ensure_ascii=False)


def test_guga_invitation_uuid_event_id_captured_and_matched(env, woken) -> None:
    db, channel = env
    event_id = "C182A9D2-9A8A-41B2-8F70-9C1ABACEBB3B"
    channel_events.ingest_inbound_event(db, channel, _invite_item(event_id))
    row = db.scalar(select(WebridgeGroupInvitation))
    assert row is not None
    assert row.message_id == event_id
    msg = db.scalar(select(Message).where(Message.external_message_id == event_id))
    assert msg is not None
    card = group_invitations.lookup_for_messages(db, channel, [msg], can_edit=True)[int(msg.id)]
    assert card["linked"] is True
    assert card["accept_url"].endswith("/accept") and "wechat-gugatool" in card["accept_url"]
    _ch, claimed_row, job = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=row.id, action="query",
    )
    db.commit()
    data = json.loads(job.payload_json or "{}")
    assert data["command"]["command_name"] == "get_group_invitation"
    assert data["command"]["params"] == {"message_id": event_id}
    claimed = guga_service.claim_commands(db, channel, _identity())
    assert claimed[0]["params"] == {"message_id": event_id}


def test_guga_invitation_accept_command_flow_uses_agent_queue(env, woken) -> None:
    db, channel = env
    channel_events.ingest_inbound_event(db, channel, _invite_item())
    row = db.scalar(select(WebridgeGroupInvitation))
    assert row is not None

    _ch, claimed_row, job = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=row.id, action="accept",
    )
    db.commit()
    assert claimed_row.status == "accepting"
    assert job.job_type == GUGA_JOB_TYPE
    assert job.max_attempts == 1
    data = json.loads(job.payload_json or "{}")
    command = data["command"]
    assert command["command_name"] == "accept_group_invitation"
    assert command["params"] == {"message_id": "7890123456789012345"}
    request_id = command["request_id"]

    claimed = guga_service.claim_commands(db, channel, _identity())
    assert [item["command_name"] for item in claimed] == ["accept_group_invitation"]
    assert claimed[0]["params"] == {"message_id": "7890123456789012345"}

    reply = guga_service.accept_command_result(
        db, channel,
        {
            "device_id": DEVICE, "request_id": request_id, "ok": True,
            "result": {"ok": True, "status": "joined", "membership_verified": True,
                       "room_id": "998877@chatroom", "room_name": "咕嘎测试群", "member_count": 5},
        },
    )
    assert reply["status"] == "completed"
    db.refresh(row)
    db.refresh(job)
    assert row.status == "joined" and row.membership_verified is True
    assert row.room_id == "998877@chatroom" and row.room_name == "咕嘎测试群"
    assert job.status == "completed"
    assert "GUGA_SECRET_TICKET" not in (job.result_json or "")


def test_guga_invitation_accepted_verified_maps_to_joined_and_redacts(env, woken) -> None:
    db, channel = env
    channel_events.ingest_inbound_event(db, channel, _invite_item("7890123456789012345"))
    row = db.scalar(select(WebridgeGroupInvitation))
    _ch, claimed_row, job = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=row.id, action="accept",
    )
    db.commit()
    claimed = guga_service.claim_commands(db, channel, _identity())
    request_id = claimed[0]["request_id"]
    flat = {
        "ok": True, "status": "accepted", "membership_verified": True,
        "room_id": "998877@chatroom", "room_name": "咕嘎测试群", "member_count": 5,
        "url": INVITE_URL, "ticket": "GUGA_SECRET_TICKET", "raw_xml": f"<msg>{INVITE_URL}</msg>",
    }
    reply = guga_service.accept_command_result(
        db, channel,
        {"device_id": DEVICE, "request_id": request_id, "ok": True, "result": flat},
    )
    assert reply["status"] == "completed"
    db.refresh(claimed_row)
    db.refresh(job)
    assert claimed_row.status == "joined" and claimed_row.membership_verified is True
    assert claimed_row.room_id == "998877@chatroom" and claimed_row.room_name == "咕嘎测试群"
    assert job.status == "completed"
    stored = job.result_json or ""
    assert "GUGA_SECRET_TICKET" not in stored and "addchatroombyinvite" not in stored and "raw_xml" not in stored


def test_guga_invitation_accept_timeout_locks_duplicate_submit(env, woken) -> None:
    db, channel = env
    channel_events.ingest_inbound_event(db, channel, _invite_item("7890123456789012300"))
    row = db.scalar(select(WebridgeGroupInvitation))
    _ch, row2, job = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=row.id, action="accept",
    )
    db.commit()
    guga_service.claim_commands(db, channel, _identity())
    job = db.get(TaskJob, job.id)
    assert job.status == "running"
    job.locked_at = now_shanghai() - timedelta(seconds=guga_service.COMMAND_RUNNING_TIMEOUT_SECONDS + 30)
    db.commit()

    reaped = guga_service.reap_stale_commands(db, channel)
    assert reaped == 1
    db.refresh(row2)
    db.refresh(job)
    assert job.status == "failed"
    assert row2.status == "unknown" and row2.request_submitted is True
    assert row2.active_job_id is None
    with pytest.raises(group_invitations.InvitationActionError) as exc:
        group_invitations.enqueue_invitation_action(
            db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=row2.id, action="accept",
        )
    assert exc.value.status_code == 409


def test_guga_invitation_requires_declared_command_capabilities(env, woken) -> None:
    db, channel = env
    channel_events.ingest_inbound_event(db, channel, _invite_item("7890123456789012400"))
    row = db.scalar(select(WebridgeGroupInvitation))
    channel.runtime_info_json = _runtime(caps=["send_text"])
    db.commit()
    with pytest.raises(group_invitations.InvitationActionError) as exc:
        group_invitations.enqueue_invitation_action(
            db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=row.id, action="accept",
        )
    assert exc.value.status_code == 400
    assert "手机端未声明" in exc.value.message


# ---------- 2. 好友申请：截留、点完即焚、接受命令、超时擦除 ----------

def test_guga_friend_request_capture_and_accept_flow(env, woken) -> None:
    db, channel = env
    result = guga_service.ingest_event(db, channel, _friend_request_envelope())
    assert result["ok"] is True

    rows = db.scalars(select(IpadFriendRequest)).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.channel_id == channel.id
    assert row.owner_wxid == OWNER
    assert row.applicant == "wxid_applicant_guga"
    assert row.nickname == "小明"
    assert row.status == "pending"
    assert row.credentials and row.credentials != "GUGA_TICKET_1"
    table_dump = json.dumps({c.name: str(getattr(row, c.name)) for c in IpadFriendRequest.__table__.columns}, ensure_ascii=False)
    assert "GUGA_TICKET_1" not in table_dump and "ENC_GUGA_1" not in table_dump
    # 好友申请凭据不能进入普通消息 / 原始事件表
    assert db.scalar(select(Message).where(Message.external_message_id == "msg_fr_1")) is None

    _ch, claimed_row, job = friend_requests.accept(db, channel.tenant_id, channel.id, row.id)
    db.commit()
    assert claimed_row.status == "submitted"
    assert claimed_row.credentials is None
    assert job.job_type == GUGA_JOB_TYPE and job.related_type == friend_requests.RELATED_TYPE
    data = json.loads(job.payload_json or "{}")
    command = data["command"]
    assert command["command_name"] == "accept_friend_request"
    assert command["params"]["encrypt_username"] == "ENC_GUGA_1"
    assert command["params"]["ticket"] == "GUGA_TICKET_1"
    assert command["params"]["scene"] == 17
    assert "request_id" not in command["params"]  # 命令信封 request_id 与微信业务 request_id 分离
    request_id = command["request_id"]

    claimed = guga_service.claim_commands(db, channel, _identity())
    assert [item["command_name"] for item in claimed] == ["accept_friend_request"]
    assert claimed[0]["params"]["ticket"] == "GUGA_TICKET_1"
    # 领取成功后落库载荷已擦除明文凭据
    db.refresh(job)
    assert "GUGA_TICKET_1" not in (job.payload_json or "")
    assert "ENC_GUGA_1" not in (job.payload_json or "")

    reply = guga_service.accept_command_result(
        db, channel,
        {"device_id": DEVICE, "request_id": request_id, "ok": True,
         "result": {"ok": True, "status": "accepted", "membership_verified": True,
                    "encryptUsername": "ENC_GUGA_1", "Ticket": "GUGA_TICKET_1",
                    "raw_xml": "<msg ticket=\"GUGA_TICKET_1\"/>"}},
    )
    assert reply["status"] == "completed"
    db.refresh(claimed_row)
    db.refresh(job)
    assert claimed_row.status == "confirmed"
    assert job.status == "completed"
    assert "GUGA_TICKET_1" not in (job.result_json or "")
    assert "ENC_GUGA_1" not in (job.result_json or "")
    # 成功后自动入队好友列表同步（咕嘎助手命令）
    followups = db.scalars(select(TaskJob).where(TaskJob.job_type == GUGA_JOB_TYPE, TaskJob.status == "pending")).all()
    assert any("get_friend_list" in (item.payload_json or "") for item in followups)


def test_guga_friend_request_timeout_scrubs_and_marks_unknown(env, woken) -> None:
    db, channel = env
    guga_service.ingest_event(db, channel, _friend_request_envelope(ticket="GUGA_TICKET_2", encrypt_username="ENC_GUGA_2"))
    row = db.scalar(select(IpadFriendRequest))
    _ch, claimed_row, job = friend_requests.accept(db, channel.tenant_id, channel.id, row.id)
    db.commit()
    guga_service.claim_commands(db, channel, _identity())
    job = db.get(TaskJob, job.id)
    job.locked_at = now_shanghai() - timedelta(seconds=guga_service.COMMAND_RUNNING_TIMEOUT_SECONDS + 30)
    db.commit()

    assert guga_service.reap_stale_commands(db, channel) == 1
    db.refresh(claimed_row)
    db.refresh(job)
    assert job.status == "failed"
    assert claimed_row.status == "unknown"
    assert claimed_row.credentials is None
    assert "GUGA_TICKET_2" not in (job.payload_json or "")
    assert "ENC_GUGA_2" not in (job.payload_json or "")


def test_guga_friend_request_capability_and_online_gate(env, woken) -> None:
    db, channel = env
    guga_service.ingest_event(db, channel, _friend_request_envelope())
    row = db.scalar(select(IpadFriendRequest))
    channel.runtime_info_json = _runtime(caps=["send_text"])
    db.commit()
    with pytest.raises(friend_requests.FriendRequestActionError) as exc:
        friend_requests.accept(db, channel.tenant_id, channel.id, row.id)
    assert exc.value.status_code == 400 and "手机端未声明" in exc.value.message

    channel.runtime_info_json = _runtime(caps=CAPS, online=False)
    db.commit()
    with pytest.raises(friend_requests.FriendRequestActionError) as exc2:
        friend_requests.accept(db, channel.tenant_id, channel.id, row.id)
    assert exc2.value.status_code == 400 and "咕嘎助手当前离线" in exc2.value.message


# ---------- 3. Web 收件箱路由、模板、动作 URL 与审计 ----------

def test_guga_web_inboxes_and_actions(provider_page_context) -> None:  # noqa: F811
    client, ids = provider_page_context
    with ids["factory"]() as db:
        channel = Channel(
            tenant_id=ids["alpha"], bot_id=ids["bot"], name="咕嘎助手", channel_type="wechat_gugatool",
            is_enabled=True, runtime_info_json=_runtime(),
        )
        db.add(channel)
        db.flush()
        inv = WebridgeGroupInvitation(
            tenant_id=ids["alpha"], channel_id=channel.id, owner_account_id=OWNER,
            message_id="7890123456789012500", inviter_external_id="wxid_guga_inviter",
            inviter_name="老王", card_title="邀请你加入群聊", card_desc="老王邀请你加入咕嘎测试群",
            status="pending",
        )
        db.add(inv)
        db.flush()
        with tenant_scope(ids["alpha"]):
            fr = friend_requests.receive(db, channel, {
                "messageType": 37,
                "from_user": "wxid_guga_web_applicant", "nick_name": "咕嘎网页申请",
                "encrypt_username": "ENC_WEB", "ticket": "TICKET_WEB", "scene": 1, "request_id": "req_web",
            })
            assert fr is not None
        db.commit()
        cid, inv_id, fr_id = int(channel.id), int(inv.id), int(fr.id)

    csrf = _login(client, "admin")

    r_inv = client.get("/chatrooms/invitations")
    assert r_inv.status_code == 200
    assert f"/channels/{cid}/wechat-gugatool/invitations/{inv_id}/accept" in r_inv.text
    assert f"/channels/{cid}/wechat-gugatool/invitations/{inv_id}/query" in r_inv.text
    assert "咕嘎测试群" in r_inv.text

    r_rooms = client.get("/chatrooms")
    assert r_rooms.status_code == 200 and "/chatrooms/invitations" in r_rooms.text

    r_fr = client.get("/contacts/requests")
    assert r_fr.status_code == 200
    assert "咕嘎网页申请" in r_fr.text
    assert f"/channels/{cid}/wechat-gugatool/requests/{fr_id}/accept" in r_fr.text
    assert "TICKET_WEB" not in r_fr.text

    with patch.object(wakeup, "notify"):
        r_inv_accept = client.post(
            f"/channels/{cid}/wechat-gugatool/invitations/{inv_id}/accept",
            headers={"X-Requested-With": "fetch", "X-CSRF-Token": csrf},
        )
        assert r_inv_accept.status_code == 200
        r_fr_accept = client.post(
            f"/channels/{cid}/wechat-gugatool/requests/{fr_id}/accept",
            headers={"X-Requested-With": "fetch", "X-CSRF-Token": csrf},
        )
        assert r_fr_accept.status_code == 200

    with ids["factory"]() as db:
        actions = {row.action for row in db.scalars(select(AuditLog)).all()}
        assert "channel.wechat-gugatool.group-invitation-accept" in actions
        assert "channel.wechat-gugatool.friend-request" in actions
        pending = db.scalars(select(TaskJob).where(TaskJob.job_type == GUGA_JOB_TYPE, TaskJob.status == "pending")).all()
        names = [json.loads(job.payload_json or "{}").get("command", {}).get("command_name") for job in pending]
        assert "accept_group_invitation" in names
        assert "accept_friend_request" in names

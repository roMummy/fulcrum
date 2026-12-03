"""平台级跨群聊天测试：多群/跨账号完整转发、指令隔离、防死循环回显、媒体转发与管理工作台。"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("LOG_DIR", tempfile.mkdtemp(prefix="group-relay-logs-"))

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.core.db import Base
from app.core.settings import settings
from app.core.tenant_context import tenant_scope
from app.core.tenant_db import tenant_session
from app.core.time import now_shanghai
from app.models.entities import Bot, Channel, Chatroom, ChatroomMember, Conversation, Message, MessageAttachment, TaskJob
from app.models.group_relay import GroupRelayMember, GroupRelayRecord, GroupRelayRoom
from app.services.group_relay import (
    GROUP_RELAY_MEDIA_JOB,
    GroupRelayError,
    create_room,
    dispatch_group_relay,
    is_relay_echo,
    process_group_relay_media_job,
    update_room,
)
from app.services.group_relay.service import MemberSpec
from test_provider_node_pages import _login, provider_page_context  # noqa: F401


@pytest.fixture()
def relay_env(tmp_path: Path, monkeypatch):
    """构造同租户下两个机器人账号（微桥 + Telegram）和三个群的隔离测试环境。"""

    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(settings, "public_base_url", "https://fulcrum.example.com")
    import app.services.outbound_files as outbound_files_mod

    monkeypatch.setattr(outbound_files_mod, "OUTBOUND_FILE_ROOT", tmp_path / "tenants")
    (tmp_path / "tenants").mkdir(parents=True, exist_ok=True)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    with tenant_scope(1), tenant_session(factory) as db:
        bot_a = Bot(tenant_id=1, name="主微信机器人", status="running", is_enabled=True)
        bot_b = Bot(tenant_id=1, name="跨账号机器人", status="running", is_enabled=True)
        db.add_all([bot_a, bot_b])
        db.flush()

        ch_webridge = Channel(
            tenant_id=1,
            bot_id=bot_a.id,
            name="微桥一号",
            channel_type="wechat_webridge",
            status="online",
            is_enabled=True,
            runtime_info_json=json.dumps({"webridge": {"device_id": "dev_a", "session_id": "sess_a", "account_id": "wxid_bot_a"}}),
        )
        ch_webridge_b = Channel(
            tenant_id=1,
            bot_id=bot_b.id,
            name="微桥二号",
            channel_type="wechat_webridge",
            status="online",
            is_enabled=True,
            runtime_info_json=json.dumps({"webridge": {"device_id": "dev_b", "session_id": "sess_b", "account_id": "wxid_bot_b"}}),
        )
        ch_tg = Channel(
            tenant_id=1,
            bot_id=bot_b.id,
            name="Telegram 桥",
            channel_type="telegram",
            status="online",
            is_enabled=True,
            adapter_config_json=json.dumps({"bot_user_id": "tg_bot_99"}),
        )
        db.add_all([ch_webridge, ch_webridge_b, ch_tg])
        db.flush()

        room_a = Chatroom(tenant_id=1, bot_id=bot_a.id, channel_id=ch_webridge.id, external_id="1001@chatroom", name="交流一群", status="synced", is_active=True)
        room_a2 = Chatroom(tenant_id=1, bot_id=bot_a.id, channel_id=ch_webridge.id, external_id="1002@chatroom", name="交流二群", status="synced", is_active=True)
        room_b = Chatroom(tenant_id=1, bot_id=bot_b.id, channel_id=ch_webridge_b.id, external_id="2001@chatroom", name="二号微信群", status="synced", is_active=True)
        room_tg = Chatroom(tenant_id=1, bot_id=bot_b.id, channel_id=ch_tg.id, external_id="-100888", name="TG 群", status="synced", is_active=True)
        db.add_all([room_a, room_a2, room_b, room_tg])
        db.flush()

        # 刻意只给 room_a 建 Conversation；room_a2/room_b/room_tg 测试转发时自动补建会话！
        conv_a = Conversation(tenant_id=1, bot_id=bot_a.id, channel_id=ch_webridge.id, channel_type="wechat_webridge", external_id="1001@chatroom", chat_type="group", title="交流一群")
        db.add(conv_a)
        db.add(
            ChatroomMember(
                tenant_id=1,
                chatroom_id=room_a.id,
                bot_id=bot_a.id,
                channel_id=ch_webridge.id,
                member_external_id="wxid_alice",
                nickname="原名Alice",
                display_name="群昵称小爱",
                status="active",
            )
        )
        db.commit()
        yield SimpleNamespace(
            db=db,
            tmp_path=tmp_path,
            ch_a=ch_webridge,
            ch_b=ch_webridge_b,
            ch_tg=ch_tg,
            room_a=room_a,
            room_a2=room_a2,
            room_b=room_b,
            room_tg=room_tg,
            conv_a=conv_a,
        )


def _event(
    *,
    external_id: str = "1001@chatroom",
    sender_id: str = "wxid_alice",
    sender_name: str = "原名Alice",
    message_type: str = "text",
    content: str = "大家晚上吃什么",
    details: dict | None = None,
) -> dict:
    return {
        "conversation": {"chat_type": "group", "external_id": external_id},
        "message": {
            "message_type": message_type,
            "content": content,
            "sender_id": sender_id,
            "sender_name": sender_name,
        },
        "details": details or {},
    }


def test_cross_bot_text_and_quote_relay_auto_creates_conversations_and_uses_group_nickname(relay_env) -> None:
    """多机器人跨渠道转发普通文字和引用回复，自动使用群昵称并补建目标群会话。"""

    db = relay_env.db
    create_room(
        db,
        name="全员大联盟",
        members=[
            MemberSpec(relay_env.room_a.id, alias="一群"),
            MemberSpec(relay_env.room_a2.id, alias="二群"),
            MemberSpec(relay_env.room_b.id, alias="副号群"),
            MemberSpec(relay_env.room_tg.id, alias="TG群"),
        ],
    )
    msg = Message(
        tenant_id=1,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        sender_id="wxid_alice",
        sender_name="原名Alice",
        content="今天吃火锅吧",
        message_type="text",
        status="received",
    )
    db.add(msg)
    db.flush()

    res = dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(content="今天吃火锅吧"),
        conversation_id=relay_env.conv_a.id,
        message_id=msg.id,
    )
    assert res is not None and res["status"] == "queued" and res["target_count"] == 3 and res["queued_count"] == 3

    jobs = db.scalars(select(TaskJob).order_by(TaskJob.id.asc())).all()
    assert len(jobs) == 3
    payloads = [json.loads(j.payload_json) for j in jobs]
    assert {p["channel_id"] for p in payloads} == {relay_env.ch_a.id, relay_env.ch_b.id, relay_env.ch_tg.id}
    for p in payloads:
        if "command" in p:
            assert p["command"]["type"] == "send_message"
            assert p["command"]["params"]["content"] == "[跨群] 群昵称小爱 (一群)：今天吃火锅吧"
        else:
            assert p["plugin_code"] == ""
            assert p["payload"]["content"] == "[跨群] 群昵称小爱 (一群)：今天吃火锅吧"

    # 引用回复保留被引用上下文
    q_msg = Message(
        tenant_id=1,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        sender_id="wxid_alice",
        sender_name="原名Alice",
        content="我赞成！",
        message_type="quote",
        status="received",
    )
    db.add(q_msg)
    db.flush()
    q_res = dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(
            message_type="quote",
            content="我赞成！",
            details={"quote_payload": {"title": "我赞成！", "ref_type": 1, "ref_name": "老王", "ref_content": "今晚八点开黑"}},
        ),
        conversation_id=relay_env.conv_a.id,
        message_id=q_msg.id,
    )
    assert q_res["status"] == "queued"
    last_job = db.scalars(select(TaskJob).order_by(TaskJob.id.desc()).limit(1)).first()
    last_data = json.loads(last_job.payload_json)
    last_content = last_data["command"]["params"]["content"] if "command" in last_data else last_data["payload"]["content"]
    assert "> 引用 老王：今晚八点开黑" in last_content and "我赞成！" in last_content

    # 引用图片、表情、链接卡片与嵌套引用绝不泄漏原始 XML
    for ref_payload, expected_ref in (
        ({"title": "好看", "ref_type": 3, "ref_name": "水牛", "ref_content": '<msg><img aeskey="abc123" md5="fff" /></msg>'}, "> 引用 水牛：[图片]"),
        ({"title": "笑死", "ref_type": 47, "ref_name": "水牛", "ref_content": '<msg><emoji fromusername="a" md5="eee" /></msg>'}, "> 引用 水牛：[表情]"),
        ({"title": "收藏了", "ref_type": 49, "ref_name": "老王", "ref_content": '<msg><appmsg><type>5</type><title>架构设计文档</title><url>https://example.com</url></appmsg></msg>'}, "> 引用 老王：[链接] 架构设计文档"),
        ({"title": "同感", "ref_type": 49, "ref_name": "老王", "ref_content": '<msg><appmsg><type>57</type><title>上一句回复</title><refermsg><type>1</type><content>原始句</content></refermsg></appmsg></msg>'}, "> 引用 老王：上一句回复"),
    ):
        res_q = dispatch_group_relay(
            db,
            relay_env.ch_a,
            _event(message_type="quote", content=ref_payload["title"], details={"quote_payload": ref_payload}),
            conversation_id=relay_env.conv_a.id,
            message_id=q_msg.id,
        )
        assert res_q["status"] == "queued"
        j = db.scalars(select(TaskJob).order_by(TaskJob.id.desc()).limit(1)).first()
        d = json.loads(j.payload_json)
        txt = d["command"]["params"]["content"] if "command" in d else d["payload"]["content"]
        assert expected_ref in txt and ref_payload["title"] in txt
        assert "<msg>" not in txt and "<img" not in txt and "<emoji" not in txt and "<appmsg>" not in txt


def test_cross_group_quote_resolves_native_target_message_id_for_image_emoji_and_text(relay_env) -> None:
    """在目标群能找到同 aeskey 图片、同 md5 表情或同正文文字时，自动下发微信原生 quote_message_id。"""

    db = relay_env.db
    create_room(
        db,
        name="原生引用同步联盟",
        members=[
            MemberSpec(relay_env.room_a.id, alias="1群"),
            MemberSpec(relay_env.room_a2.id, alias="2群"),
            MemberSpec(relay_env.room_tg.id, alias="TG群"),
        ],
    )
    conv_a2 = Conversation(
        tenant_id=1,
        bot_id=relay_env.ch_a.bot_id,
        channel_id=relay_env.ch_a.id,
        channel_type="wechat_webridge",
        external_id=relay_env.room_a2.external_id,
        chat_type="group",
        title="交流二群",
    )
    db.add(conv_a2)
    db.flush()

    # 目标群 2 已存在机器人先前转发过去的图片（本地号 1466）、表情（本地号 1463）和文字（本地号 1464）
    db.add_all([
        Message(
            tenant_id=1,
            conversation_id=conv_a2.id,
            direction="out",
            message_type="image",
            external_message_id="1466",
            content='<msg><img aeskey="cbe97e01f3448da9e5fd7719afba17a8" md5="6761d37892e" /></msg>',
            status="sent",
        ),
        Message(
            tenant_id=1,
            conversation_id=conv_a2.id,
            direction="out",
            message_type="emoji",
            external_message_id="1463",
            content='<msg><emoji md5="86e39ed217e030265ff636293f7ae540" type="2" /></msg>',
            status="sent",
        ),
        Message(
            tenant_id=1,
            conversation_id=conv_a2.id,
            direction="in",
            message_type="text",
            external_message_id="6168560572065054859",
            content="收工",
            status="received",
        ),
    ])
    db.flush()

    # 1. 1群引用图片（引用里的 md5 不同但 aeskey 一致）-> 2群收到原生 quote_message_id=1466，TG 群自动降级文本引用
    dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(
            message_type="quote",
            content="这张拍得不错",
            details={"quote_payload": {"title": "这张拍得不错", "ref_type": 3, "ref_name": "水牛", "ref_content": '<msg><img aeskey="cbe97e01f3448da9e5fd7719afba17a8" md5="other_thumb_md5" /></msg>'}},
        ),
        conversation_id=relay_env.conv_a.id,
        message_id=None,
    )
    jobs_1 = [json.loads(j.payload_json) for j in db.scalars(select(TaskJob).order_by(TaskJob.id.asc())).all()]
    wb_img_quote = next(p["command"]["params"] for p in jobs_1 if p["channel_id"] == relay_env.ch_a.id)
    assert wb_img_quote["quote_message_id"] == "1466"
    assert wb_img_quote["content"] == "[跨群] 群昵称小爱 (1群)：这张拍得不错"
    tg_img_quote = next(p["payload"]["content"] for p in jobs_1 if p["channel_id"] == relay_env.ch_tg.id)
    assert "> 引用 水牛：[图片]" in tg_img_quote

    # 2. 1群引用表情（同时覆盖 XML 格式与微信客户端冒号分隔 "wxid:ts:0:<md5>::0" 格式）-> 2群收到原生 quote_message_id=1463
    for emoji_ref_content, reply_txt in (
        ('<msg><emoji md5="86e39ed217e030265ff636293f7ae540" /></msg>', "笑死我了"),
        ("Jyunere:1796043514036:0:86e39ed217e030265ff636293f7ae540::0", "嗯哼"),
    ):
        dispatch_group_relay(
            db,
            relay_env.ch_a,
            _event(
                message_type="quote",
                content=reply_txt,
                details={"quote_payload": {"title": reply_txt, "ref_type": 47, "ref_name": "水牛", "ref_content": emoji_ref_content}},
            ),
            conversation_id=relay_env.conv_a.id,
            message_id=None,
        )
        jobs_2 = [json.loads(j.payload_json) for j in db.scalars(select(TaskJob).order_by(TaskJob.id.desc()).limit(2)).all()]
        wb_emoji_quote = next(p["command"]["params"] for p in jobs_2 if p["channel_id"] == relay_env.ch_a.id)
        assert wb_emoji_quote["quote_message_id"] == "1463"
        assert wb_emoji_quote["content"] == f"[跨群] 群昵称小爱 (1群)：{reply_txt}"

    # 3. 1群引用「2群发过来带前缀的文字」-> 双向命中 2群原消息 6168560572065054859
    dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(
            message_type="quote",
            content="我也收工",
            details={"quote_payload": {"title": "我也收工", "ref_type": 1, "ref_name": "机器人", "ref_content": "[跨群] 水牛 (2群)：收工"}},
        ),
        conversation_id=relay_env.conv_a.id,
        message_id=None,
    )
    jobs_3 = [json.loads(j.payload_json) for j in db.scalars(select(TaskJob).order_by(TaskJob.id.desc()).limit(2)).all()]
    wb_text_quote = next(p["command"]["params"] for p in jobs_3 if p["channel_id"] == relay_env.ch_a.id)
    assert wb_text_quote["quote_message_id"] == "6168560572065054859"
    assert wb_text_quote["content"] == "[跨群] 群昵称小爱 (1群)：我也收工"


def test_cross_group_media_quote_reply_resolves_native_quote_and_fallback(relay_env) -> None:
    """微信 8.0.x 引用表情/图片并发表情/图片时，前置提示原生引用目标群原消息，无原生支持时降级为清晰引用摘要。"""

    db = relay_env.db
    create_room(
        db,
        name="媒体引用回复联盟",
        members=[
            MemberSpec(relay_env.room_a.id, alias="1群"),
            MemberSpec(relay_env.room_a2.id, alias="2群"),
            MemberSpec(relay_env.room_tg.id, alias="TG群"),
        ],
    )
    conv_a2 = Conversation(
        tenant_id=1,
        bot_id=relay_env.ch_a.bot_id,
        channel_id=relay_env.ch_a.id,
        channel_type="wechat_webridge",
        external_id=relay_env.room_a2.external_id,
        chat_type="group",
        title="交流二群",
    )
    db.add(conv_a2)
    db.flush()

    # 1群被引用原表情（svrid=8514631080268772418）与 2群对应的同 md5 表情（external_message_id=1489）
    src_emoji = Message(
        tenant_id=1,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        sender_id="wxid_alice",
        sender_name="小爱",
        message_type="emoji",
        external_message_id="8514631080268772418",
        content='<msg><emoji md5="86e39ed217e030265ff636293f7ae540" type="2" /></msg>',
        status="received",
    )
    tgt_emoji = Message(
        tenant_id=1,
        conversation_id=conv_a2.id,
        direction="out",
        message_type="emoji",
        external_message_id="1489",
        content='<msg><emoji md5="86e39ed217e030265ff636293f7ae540" type="2" /></msg>',
        status="sent",
    )
    # 1群被引用原图片与 2群同 aeskey 图片（1466）
    src_img = Message(
        tenant_id=1,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        sender_id="wxid_alice",
        sender_name="小爱",
        message_type="image",
        external_message_id="8514631080268772999",
        content='<msg><img aeskey="cbe97e01f3448da9e5fd7719afba17a8" md5="src_md5" /></msg>',
        status="received",
    )
    tgt_img = Message(
        tenant_id=1,
        conversation_id=conv_a2.id,
        direction="out",
        message_type="image",
        external_message_id="1466",
        content='<msg><img aeskey="cbe97e01f3448da9e5fd7719afba17a8" md5="tgt_md5" /></msg>',
        status="sent",
    )
    reply_emoji_xml = (
        '<msg><emoji md5="a02a5b6bb29c74260e55704a7d4a58ea" type="2"></emoji>'
        "  <extcommoninfo>\n\t<refermsg>\n\t\t<svrid>8514631080268772418</svrid>\n"
        "\t\t<createtime>1796043796</createtime>\n\t</refermsg>\n</extcommoninfo>\n</msg>"
    )
    reply_emoji_msg = Message(
        tenant_id=1,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        sender_id="wxid_alice",
        sender_name="小爱",
        message_type="emoji",
        external_message_id="wx_emoji_reply_1",
        content=reply_emoji_xml,
        status="received",
    )
    db.add_all([src_emoji, tgt_emoji, src_img, tgt_img, reply_emoji_msg])
    db.flush()

    # 预先写入已下载附件以便验证 TG 群也能立即收到带引用摘要的降级提示
    media_dir = relay_env.tmp_path / "inbound_media" / f"channel_{relay_env.ch_a.id}"
    media_dir.mkdir(parents=True, exist_ok=True)
    att = MessageAttachment(
        tenant_id=1,
        message_id=reply_emoji_msg.id,
        channel_id=relay_env.ch_a.id,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        attachment_type="emoji",
        provider="wechat_webridge",
        status="downloaded",
        mime_type="image/gif",
    )
    db.add(att)
    db.flush()
    file_path = media_dir / f"attachment_{att.id}.gif"
    file_path.write_bytes(b"GIF89a" + b"\x00" * 16)
    att.storage_path = str(file_path)
    db.flush()

    res = dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(
            message_type="emoji",
            content=reply_emoji_xml,
            details={"content_xml": reply_emoji_xml, "media": {"emoji_md5": "a02a5b6bb29c74260e55704a7d4a58ea"}},
        ),
        conversation_id=relay_env.conv_a.id,
        message_id=reply_emoji_msg.id,
    )
    assert res["status"] == "queued" and res["queued_count"] == 2
    rec = db.get(GroupRelayRecord, res["record_id"])
    assert rec is not None and rec.summary == "[引用回复表情]"

    jobs = [json.loads(j.payload_json) for j in db.scalars(select(TaskJob).order_by(TaskJob.id.asc())).all()]
    wb_cmds = [p["command"] for p in jobs if p["channel_id"] == relay_env.ch_a.id]
    assert [c["type"] for c in wb_cmds] == ["send_message", "forward_message"]
    assert wb_cmds[0]["params"]["quote_message_id"] == "1489"
    assert wb_cmds[0]["params"]["content"] == "[跨群] 群昵称小爱 (1群) 回复了表情"
    assert wb_cmds[1]["params"]["message_id"] == "wx_emoji_reply_1"

    tg_payload = next(p["payload"] for p in jobs if p["channel_id"] == relay_env.ch_tg.id)
    assert "回复了表情" in tg_payload["content"]
    assert "> 引用 群昵称小爱：[表情]" in tg_payload["content"]
    assert "<msg>" not in tg_payload["content"] and "<refermsg>" not in tg_payload["content"]

    # 2. 引用图片并发表情 -> 精准原生引用 2群图片 1466
    reply_img_quote_xml = (
        '<msg><emoji md5="b12a5b6bb29c74260e55704a7d4a58eb" type="2"></emoji>'
        "<extcommoninfo><refermsg><svrid>8514631080268772999</svrid></refermsg></extcommoninfo></msg>"
    )
    reply_img_quote_msg = Message(
        tenant_id=1,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        sender_id="wxid_alice",
        sender_name="小爱",
        message_type="emoji",
        external_message_id="wx_emoji_reply_2",
        content=reply_img_quote_xml,
        status="received",
    )
    db.add(reply_img_quote_msg)
    db.flush()

    res_2 = dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(message_type="emoji", content=reply_img_quote_xml, details={"content_xml": reply_img_quote_xml}),
        conversation_id=relay_env.conv_a.id,
        message_id=reply_img_quote_msg.id,
    )
    latest_wb = [
        json.loads(j.payload_json)["command"]
        for j in db.scalars(
            select(TaskJob)
            .where(TaskJob.related_type == "group_relay_record", TaskJob.related_id == res_2["record_id"])
            .order_by(TaskJob.id.asc())
        ).all()
        if "command" in json.loads(j.payload_json)
    ]
    assert [c["type"] for c in latest_wb] == ["send_message", "forward_message"]
    assert latest_wb[0]["params"]["quote_message_id"] == "1466"
    assert latest_wb[0]["params"]["content"] == "[跨群] 群昵称小爱 (1群) 回复了表情"
    assert latest_wb[1]["params"]["message_id"] == "wx_emoji_reply_2"

    # 同时验证异步等待媒体任务保留了 media_quote_payload，跨账号/跨渠道补发时仍带引用上下文
    wait_job = db.scalar(
        select(TaskJob).where(
            TaskJob.job_type == GROUP_RELAY_MEDIA_JOB,
            TaskJob.related_id == res_2["record_id"],
        )
    )
    assert wait_job is not None
    wait_payload = json.loads(wait_job.payload_json)
    assert wait_payload["media_quote_payload"]["ref_type"] == 3
    assert "cbe97e01f3448da9e5fd7719afba17a8" in wait_payload["media_quote_payload"]["ref_content"]


def test_commands_plugins_mentions_and_relay_echoes_never_cross_group_or_loop(relay_env) -> None:
    """指令、@机器人、已命中插件/群功能的消息绝不转发；跨账号回显与指纹命中直接拦截。"""

    db = relay_env.db
    room = create_room(
        db,
        name="防指令防环路联盟",
        members=[
            MemberSpec(relay_env.room_a.id),
            MemberSpec(relay_env.room_b.id),
        ],
    )

    # 1. 带指令前缀不转发
    r1 = dispatch_group_relay(db, relay_env.ch_a, _event(content="#天气 北京"), conversation_id=relay_env.conv_a.id, message_id=None)
    assert r1["status"] == "skipped" and r1["reason"] == "command_prefix"

    # 2. @机器人不转发
    r2 = dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(content="帮我总结一下", details={"mentioned_self": True}),
        conversation_id=relay_env.conv_a.id,
        message_id=None,
    )
    assert r2["status"] == "skipped" and r2["reason"] == "mentioned_bot"

    # 3. 已命中其他插件不转发（例如无前缀的“签到”）
    fake_report = SimpleNamespace(matched_plugin_codes=("message_sign",))
    r3 = dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(content="签到"),
        conversation_id=relay_env.conv_a.id,
        message_id=None,
        dispatch_report=fake_report,
    )
    assert r3["status"] == "skipped" and r3["reason"] == "plugin_matched"

    # 4. 已命中群功能不转发（例如“潜水排行”）
    r4 = dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(content="潜水排行"),
        conversation_id=relay_env.conv_a.id,
        message_id=None,
        executed_features=["inactive_rank"],
    )
    assert r4["status"] == "skipped" and r4["reason"] == "group_feature_consumed"

    assert db.scalars(select(TaskJob)).all() == []

    # 5. 目标群收到带 [跨群] 前缀的消息、或来自同租户另一机器人账号 wxid_bot_a 的消息 -> 判定为回显
    assert is_relay_echo(db, relay_env.ch_b, _event(external_id="2001@chatroom", content="[跨群] 小爱 (交流一群)：你好")) is True
    assert is_relay_echo(db, relay_env.ch_b, _event(external_id="2001@chatroom", sender_id="wxid_bot_a", content="签到")) is True

    # 6. 无前缀的媒体转发指纹防环路：群 A 刚转发过 md5=abc123 的图片，群 B 在 90 秒内收到同 md5 图片自动识别为回显
    img_msg = Message(
        tenant_id=1,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        sender_id="wxid_alice",
        sender_name="小爱",
        content="[图片]",
        message_type="image",
        external_message_id="wx_msg_img_1",
        status="received",
    )
    db.add(img_msg)
    db.flush()
    db.add(
        GroupRelayRecord(
            tenant_id=1,
            room_id=room.id,
            source_chatroom_id=relay_env.room_a.id,
            source_channel_id=relay_env.ch_a.id,
            source_message_id=img_msg.id,
            message_type="image",
            sender_name="小爱",
            summary="[图片]",
            fingerprint=__import__("app.services.group_relay.anti_loop", fromlist=["build_relay_fingerprint"]).build_relay_fingerprint(
                room.id, "image", content="[图片]", media_key="md5_abc123"
            ),
            target_count=1,
            queued_count=1,
            status="queued",
        )
    )
    db.flush()
    assert is_relay_echo(
        db,
        relay_env.ch_b,
        _event(external_id="2001@chatroom", sender_id="wxid_other", message_type="image", content="[图片]", details={"media": {"image_md5": "md5_abc123"}}),
    ) is True


def test_full_media_relay_uses_native_forward_on_same_webridge_and_transfer_cross_channel(relay_env) -> None:
    """同微桥渠道优先原生 forward，跨账号/跨渠道用已下载附件完整转传，未下载时入队异步等待。"""

    db = relay_env.db
    create_room(
        db,
        name="媒体完整转发群",
        members=[
            MemberSpec(relay_env.room_a.id, alias="一群"),
            MemberSpec(relay_env.room_a2.id, alias="二群"),
            MemberSpec(relay_env.room_b.id, alias="副号群"),
            MemberSpec(relay_env.room_tg.id, alias="TG群"),
        ],
    )

    # 准备一条已下载完成的图片消息
    img_msg = Message(
        tenant_id=1,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        sender_id="wxid_alice",
        sender_name="小爱",
        content="[图片]",
        message_type="image",
        external_message_id="wx_img_888",
        status="received",
    )
    db.add(img_msg)
    db.flush()

    media_dir = relay_env.tmp_path / "inbound_media" / f"channel_{relay_env.ch_a.id}"
    media_dir.mkdir(parents=True, exist_ok=True)
    att = MessageAttachment(
        tenant_id=1,
        message_id=img_msg.id,
        channel_id=relay_env.ch_a.id,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        attachment_type="image",
        provider="wechat_webridge",
        status="downloaded",
        mime_type="image/png",
    )
    db.add(att)
    db.flush()
    file_path = media_dir / f"attachment_{att.id}.png"
    file_path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    att.storage_path = str(file_path)
    db.flush()

    res = dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(message_type="image", content="[图片]", details={"media": {"image_md5": "md5_img_888"}}),
        conversation_id=relay_env.conv_a.id,
        message_id=img_msg.id,
    )
    assert res["status"] == "queued" and res["queued_count"] == 3

    jobs = db.scalars(select(TaskJob).order_by(TaskJob.id.asc())).all()
    payloads = [json.loads(j.payload_json) for j in jobs]
    # 1. 同微桥账号（room_a2）：文字头 + 原生 forward_message 命令，且可被 claim_commands 正常认领
    same_ch = [p["command"] for p in payloads if p["channel_id"] == relay_env.ch_a.id]
    assert [c["type"] for c in same_ch] == ["send_message", "forward_message"]
    assert same_ch[1]["params"]["message_id"] == "wx_img_888"
    # 2. 跨账号微桥（room_b）：文字头 + send_image 命令（带 outbound-files URL）
    cross_wb = [p["command"] for p in payloads if p["channel_id"] == relay_env.ch_b.id]
    assert [c["type"] for c in cross_wb] == ["send_message", "send_image"]
    assert cross_wb[1]["params"]["image_path"].startswith(f"https://fulcrum.example.com/outbound-files/{relay_env.ch_b.id}/")
    # 3. 跨渠道 Telegram（room_tg）：带 caption 的 base64 图片
    tg_jobs = [p["payload"] for p in payloads if p["channel_id"] == relay_env.ch_tg.id]
    assert len(tg_jobs) == 1 and tg_jobs[0]["message_type"] == "image" and tg_jobs[0]["base64"]

    # 4. 真实经过 WeBridge claim_commands 认领验证，确保不会被普通出站链路拒绝
    from app.services.wechat_webridge.service import claim_commands

    claimed_a = claim_commands(db, relay_env.ch_a, {"device_id": "dev_a", "session_id": "sess_a", "account_id": "wxid_bot_a"}, limit=10)
    claimed_b = claim_commands(db, relay_env.ch_b, {"device_id": "dev_b", "session_id": "sess_b", "account_id": "wxid_bot_b"}, limit=10)
    assert [c["command_name"] for c in claimed_a] == ["send_message", "forward_message"]
    assert [c["command_name"] for c in claimed_b] == ["send_message", "send_image"]


def test_deferred_media_relay_job_waits_and_delivers_after_download(relay_env) -> None:
    """未预先下载的跨账号图片自动入队等待任务；手机上传完成后补发真实图片，不阻塞主调度。"""

    db = relay_env.db
    create_room(
        db,
        name="异步媒体转发",
        members=[
            MemberSpec(relay_env.room_a.id, alias="一群"),
            MemberSpec(relay_env.room_b.id, alias="副号群"),
        ],
    )
    img_msg = Message(
        tenant_id=1,
        conversation_id=relay_env.conv_a.id,
        direction="in",
        sender_id="wxid_alice",
        sender_name="小爱",
        content="[图片]",
        message_type="image",
        external_message_id="wx_img_pending_1",
        status="received",
    )
    db.add(img_msg)
    db.flush()

    res = dispatch_group_relay(
        db,
        relay_env.ch_a,
        _event(message_type="image", content="[图片]"),
        conversation_id=relay_env.conv_a.id,
        message_id=img_msg.id,
    )
    assert res["status"] == "waiting_media"

    wait_job = db.scalar(select(TaskJob).where(TaskJob.job_type == GROUP_RELAY_MEDIA_JOB))
    assert wait_job is not None
    payload = json.loads(wait_job.payload_json)

    # 附件尚在下载中 -> 延期不报错
    first_pass = process_group_relay_media_job(db, wait_job, payload)
    assert first_pass["status"] == "deferred"

    # 模拟手机上传完毕
    att = db.scalar(select(MessageAttachment).where(MessageAttachment.message_id == img_msg.id))
    assert att is not None
    media_dir = relay_env.tmp_path / "inbound_media" / f"channel_{relay_env.ch_a.id}"
    media_dir.mkdir(parents=True, exist_ok=True)
    file_path = media_dir / f"attachment_{att.id}.jpg"
    file_path.write_bytes(b"\xff\xd8\xff" + b"\x00" * 32)
    att.storage_path = str(file_path)
    att.mime_type = "image/jpeg"
    att.status = "downloaded"
    db.flush()

    second_pass = process_group_relay_media_job(db, wait_job, payload)
    assert second_pass["status"] == "queued" and second_pass["media_ready"] is True
    record = db.get(GroupRelayRecord, res["record_id"])
    assert record.status == "queued" and record.queued_count == 1


def test_relay_web_workbench_crud_validation_and_permissions(provider_page_context) -> None:  # noqa: F811
    """验证 /chatrooms/relays 工作台页面的权限、校验、创建、编辑、开关与删除全链路。"""

    client, ids = provider_page_context
    with ids["factory"]() as db:
        room1 = Chatroom(tenant_id=ids["alpha"], bot_id=ids["bot"], channel_id=ids["channel_id"], external_id="r1@chatroom", name="运营一群", status="synced", is_active=True)
        room2 = Chatroom(tenant_id=ids["alpha"], bot_id=ids["bot"], channel_id=ids["channel_id"], external_id="r2@chatroom", name="运营二群", status="synced", is_active=True)
        room3 = Chatroom(tenant_id=ids["alpha"], bot_id=ids["bot"], channel_id=ids["channel_id"], external_id="r3@chatroom", name="运营三群", status="synced", is_active=True)
        db.add_all([room1, room2, room3])
        db.commit()
        r1, r2, r3 = int(room1.id), int(room2.id), int(room3.id)

    # 只读成员可以查看页面，但不能创建
    _login(client, "readonly")
    view_resp = client.get("/chatrooms/relays")
    assert view_resp.status_code == 200 and "跨群聊天" in view_resp.text and "运营一群" in view_resp.text
    assert client.post("/chatrooms/relays", data={"name": "越权房间"}).status_code == 403

    csrf = _login(client, "operator")
    # 少于 2 个群返回 422 且保留输入
    bad = client.post(
        "/chatrooms/relays",
        data={"csrf_token": csrf, "name": "单群测试", "chatroom_ids": [str(r1)], f"send_{r1}": "1", f"recv_{r1}": "1"},
    )
    assert bad.status_code == 422 and "至少需要选择 2 个群聊" in bad.text and 'value="单群测试"' in bad.text

    # 正常创建房间
    created = client.post(
        "/chatrooms/relays",
        data={
            "csrf_token": csrf,
            "name": "交流互联房间",
            "prefix_template": "[跨群] {sender} ({group})：",
            "skip_commands": "1",
            "relay_media": "1",
            "relay_quote": "1",
            "show_source_group": "1",
            "is_enabled": "1",
            "chatroom_ids": [str(r1), str(r2)],
            f"send_{r1}": "1",
            f"recv_{r1}": "1",
            f"alias_{r1}": "一群",
            f"send_{r2}": "1",
            f"recv_{r2}": "1",
            f"alias_{r2}": "二群",
        },
        follow_redirects=False,
    )
    assert created.status_code == 303 and "/chatrooms/relays?room_id=" in created.headers["location"]

    with ids["factory"]() as db:
        room = db.scalar(select(GroupRelayRoom).where(GroupRelayRoom.name == "交流互联房间"))
        assert room is not None
        room_id = int(room.id)

    # 同一群不能再被第二个房间占用
    conflict = client.post(
        "/chatrooms/relays",
        data={
            "csrf_token": csrf,
            "name": "冲突房间",
            "chatroom_ids": [str(r1), str(r3)],
            f"send_{r1}": "1",
            f"recv_{r1}": "1",
            f"send_{r3}": "1",
            f"recv_{r3}": "1",
        },
    )
    assert conflict.status_code == 422 and "已加入房间「交流互联房间」" in conflict.text

    # 异步暂停开关
    toggled = client.post(
        f"/chatrooms/relays/{room_id}/toggle",
        json={"value": False},
        headers={"X-CSRF-Token": csrf, "X-Requested-With": "fetch"},
    )
    assert toggled.status_code == 200 and toggled.json()["ok"] is True and "已暂停" in toggled.json()["notice"]

    # 更新房间并加入第三个群
    updated = client.post(
        f"/chatrooms/relays/{room_id}",
        data={
            "csrf_token": csrf,
            "name": "三群大联盟",
            "prefix_template": "[跨群] {sender} ({group})：",
            "skip_commands": "1",
            "relay_media": "1",
            "relay_quote": "1",
            "show_source_group": "1",
            "is_enabled": "1",
            "chatroom_ids": [str(r1), str(r2), str(r3)],
            f"send_{r1}": "1",
            f"recv_{r1}": "1",
            f"send_{r2}": "1",
            f"recv_{r2}": "1",
            f"send_{r3}": "1",
            f"recv_{r3}": "1",
        },
        follow_redirects=False,
    )
    assert updated.status_code == 303

    # 删除房间
    deleted = client.post(f"/chatrooms/relays/{room_id}/delete", data={"csrf_token": csrf}, follow_redirects=False)
    assert deleted.status_code == 303
    with ids["factory"]() as db:
        assert db.scalar(select(GroupRelayRoom).where(GroupRelayRoom.id == room_id)) is None


def test_relay_workbench_browser_multi_viewport_layout(provider_page_context) -> None:  # noqa: F811
    """真实浏览器验证跨群聊天工作台在 1440 / 1024 / 390 下布局整洁、无横向溢出并生成验收截图。"""

    playwright = pytest.importorskip("playwright.sync_api")
    from test_group_plugin_settings_browser import _application_server

    client, ids = provider_page_context
    with ids["factory"]() as db:
        bot2 = Bot(tenant_id=ids["alpha"], name="跨号微桥机器人", status="running", is_enabled=True)
        db.add(bot2)
        db.flush()
        ch2 = Channel(tenant_id=ids["alpha"], bot_id=bot2.id, name="微桥二号", channel_type="wechat_webridge", status="online", is_enabled=True)
        db.add(ch2)
        db.flush()
        r1 = Chatroom(tenant_id=ids["alpha"], bot_id=ids["bot"], channel_id=ids["channel_id"], external_id="ui1@chatroom", name="Fulcrum 一群", member_count=48, status="synced", is_active=True)
        r2 = Chatroom(tenant_id=ids["alpha"], bot_id=ids["bot"], channel_id=ids["channel_id"], external_id="ui2@chatroom", name="Fulcrum 二群", member_count=32, status="synced", is_active=True)
        r3 = Chatroom(tenant_id=ids["alpha"], bot_id=bot2.id, channel_id=ch2.id, external_id="ui3@chatroom", name="外部合作群", member_count=19, status="synced", is_active=True)
        db.add_all([r1, r2, r3])
        db.flush()
        with tenant_scope(ids["alpha"]):
            room = create_room(
                db,
                name="核心产品多群互通",
                members=[
                    MemberSpec(r1.id, alias="一群"),
                    MemberSpec(r3.id, alias="合作群"),
                ],
            )
            db.add(
                GroupRelayRecord(
                    tenant_id=ids["alpha"],
                    room_id=room.id,
                    source_chatroom_id=r1.id,
                    source_channel_id=ids["channel_id"],
                    message_type="text",
                    sender_name="小爱",
                    summary="今晚新版本已经上线，大家可以体验一下",
                    fingerprint="demo-fp-1",
                    target_count=1,
                    queued_count=1,
                    status="queued",
                )
            )
        db.commit()

    _login(client, "operator")
    out_dir = Path(".run/group-relay-screenshots")
    out_dir.mkdir(parents=True, exist_ok=True)
    with _application_server(client) as base_url:
        with playwright.sync_playwright() as p:
            browser = p.chromium.launch(executable_path="/usr/bin/google-chrome", headless=True)
            try:
                for width, height in ((1440, 900), (1024, 768), (390, 844)):
                    ctx = browser.new_context(viewport={"width": width, "height": height}, reduced_motion="reduce")
                    page = ctx.new_page()
                    errors: list[str] = []
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    page.goto(f"{base_url}/chatrooms/relays")
                    playwright.expect(page.locator("h1")).to_have_text("跨群聊天")
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
                    page.screenshot(path=str(out_dir / f"group-relays-{width}.png"), full_page=True)
                    assert not errors, errors
                    ctx.close()
            finally:
                browser.close()

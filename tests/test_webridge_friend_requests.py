"""微桥 8080 同意好友申请（零 DB 迁移极简版）全链路回归测试。

覆盖：
1. 入站截留（friend_request、raw_message_type=37 及 XML 兜底、拒绝 XXE/DOCTYPE、零落入 raw_webhook_events/messages）；
2. 加密存储、幂等去重与缺凭据 unavailable；
3. 点完即焚（认领清空 row.credentials）、业务 request_id 与命令信封 request_id 隔离、
   claim_commands/accept_command_result/reap_stale_commands 后库内零明文 encrypt_username/ticket；
4. confirmed 自动触发 friends_all + wakeup.notify、rejected/unknown/超时、operation_feedback 中文摘要；
5. Web 路由（GET /contacts/requests 增量上下文与离线超时回收、POST /wechat-webridge/requests/{id}/accept 权限/CSRF/跨租户/离线/能力/审计）。
"""

from __future__ import annotations

import base64
import json
import os
import tempfile
from datetime import timedelta
from unittest.mock import patch

os.environ.setdefault("LOG_DIR", tempfile.mkdtemp(prefix="webridge-friend-requests-logs-"))

import pytest
from sqlalchemy import select

from app.core.settings import settings
from app.core.tenant_context import tenant_scope
from app.core.time import now_shanghai
from app.models.entities import (
    AuditLog,
    Channel,
    IpadFriendRequest,
    Message,
    RawWebhookEvent,
    TaskJob,
)
from app.services.channel_events import ingest_inbound_event
from app.services.operation_feedback import build_operation_status
from app.services.task_queue import parse_job_payload
from app.services.wechat_webridge import friend_requests, service, wakeup
from tests.test_ai_chat import _session
from tests.test_ai_dispatch import _seed
from test_provider_node_pages import _login, provider_page_context  # noqa: F401

OWNER = "wxid_webridge_owner"
IDENTITY = {"device_id": "dev_fr_1", "session_id": "sess_fr_1", "account_id": OWNER}
SECRET_V1 = "v3_secret_encrypt_user_001@stranger"
SECRET_V2 = "v4_secret_ticket_token_999"


def _runtime(*, account_id: str = OWNER, online: bool = True, capabilities: list[str] | None = None) -> str:
    caps = ["accept_friend_request", "friends_all"] if capabilities is None else capabilities
    return json.dumps(
        {
            "webridge": {
                "device_id": IDENTITY["device_id"],
                "session_id": IDENTITY["session_id"],
                "account_id": account_id,
                "online": online,
                "last_seen_at": now_shanghai().isoformat(),
                "capabilities": caps,
            }
        }
    )


def _fr_payload(
    *,
    event_name: str = "friend_request",
    msg_type: str = "friend_request",
    raw_message_type: int | None = None,
    encrypt_username: str | None = SECRET_V1,
    ticket: str | None = SECRET_V2,
    scene: int = 3,
    request_id: str = "wx_biz_req_888",
    from_user: str = "wxid_applicant_1",
    nick_name: str = "新好友A",
    source_xml: str = "",
) -> dict:
    body: dict = {
        "msg_type": msg_type,
        "from_user": from_user,
        "nick_name": nick_name,
        "scene": scene,
    }
    if raw_message_type is not None:
        body["raw_message_type"] = raw_message_type
    if encrypt_username is not None:
        body["encrypt_username"] = encrypt_username
    if ticket is not None:
        body["ticket"] = ticket
    if request_id:
        body["request_id"] = request_id
    if source_xml:
        body["source_xml"] = source_xml
    return {"event_name": event_name, "account_id": OWNER, "body": body}


@pytest.fixture(autouse=True)
def _secret_key(monkeypatch):
    monkeypatch.setattr(settings, "plugin_secret_key", base64.urlsafe_b64encode(b"w" * 32).decode())


@pytest.fixture()
def env():
    db = _session()
    channel = _seed(db)
    channel.runtime_info_json = _runtime()
    db.commit()
    with tenant_scope(channel.tenant_id):
        yield db, channel


@pytest.fixture()
def woken():
    calls: list[tuple[int, float]] = []
    with patch.object(wakeup, "notify", lambda channel_id, delay=0.0: calls.append((channel_id, delay))):
        yield calls


# ---------- 1. 入站截留、加密暂存与 unavailable ----------

def test_inbound_interception_skips_raw_events_and_messages_and_encrypts_creds(env) -> None:
    db, channel = env

    # 1) 标准 friend_request 事件被截留，不写 raw_webhook_events 和 messages
    res = ingest_inbound_event(db, channel, _fr_payload())
    assert res["ok"] is True and res["ignored"] is True and res["mapped"] is False
    assert res["reason"] == "webridge_friend_request_captured"
    assert db.scalars(select(RawWebhookEvent)).all() == []
    assert db.scalars(select(Message)).all() == []

    rows = db.scalars(select(IpadFriendRequest)).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.status == "pending"
    assert row.owner_wxid == OWNER
    assert row.applicant == "wxid_applicant_1"
    assert row.nickname == "新好友A"
    assert row.credentials is not None
    # 数据库中严禁出现明文 encrypt_username 或 ticket
    assert SECRET_V1 not in row.credentials
    assert SECRET_V2 not in row.credentials

    # 2) 重复投递幂等去重
    ingest_inbound_event(db, channel, _fr_payload())
    assert len(db.scalars(select(IpadFriendRequest)).all()) == 1

    # 3) 退回普通 message 且 raw_message_type=37 + XML 兜底同样截留解析
    xml_v1 = "v3_xml_user_2@stranger"
    xml_v2 = "v4_xml_ticket_2"
    xml_body = (
        f'<msg fromusername="wxid_applicant_2" fromnickname="XML好友" '
        f'encryptusername="{xml_v1}" ticket="{xml_v2}" scene="15" content="你好"/>'
    )
    res2 = ingest_inbound_event(
        db,
        channel,
        _fr_payload(
            event_name="message",
            msg_type="text",
            raw_message_type=37,
            encrypt_username=None,
            ticket=None,
            from_user="",
            nick_name="",
            request_id="",
            source_xml=xml_body,
        ),
    )
    assert res2["reason"] == "webridge_friend_request_captured"
    assert db.scalars(select(RawWebhookEvent)).all() == []
    assert db.scalars(select(Message)).all() == []
    rows = db.scalars(select(IpadFriendRequest).order_by(IpadFriendRequest.id)).all()
    assert len(rows) == 2
    assert rows[1].status == "pending" and rows[1].applicant == "wxid_applicant_2" and rows[1].nickname == "XML好友"

    # 4) 缺失凭据或 DOCTYPE/XXE -> 落 unavailable，credentials=None，绝不盲调
    ingest_inbound_event(
        db,
        channel,
        _fr_payload(
            encrypt_username="",
            ticket="",
            request_id="req_missing_1",
            from_user="wxid_applicant_3",
            source_xml='<!DOCTYPE foo [<!ENTITY xxe "bar">]><msg encryptusername="a" ticket="b"/>',
        ),
    )
    rows = db.scalars(select(IpadFriendRequest).order_by(IpadFriendRequest.id)).all()
    assert len(rows) == 3
    assert rows[2].status == "unavailable" and rows[2].credentials is None
    with pytest.raises(friend_requests.FriendRequestActionError) as exc_unavail:
        friend_requests.accept(db, channel.tenant_id, channel.id, rows[2].id)
    assert exc_unavail.value.status_code == 409


# ---------- 2. 点完即焚、命令信封隔离、状态机与自动同步好友 ----------

def test_accept_burn_on_read_scrub_on_claim_and_sync_friends_on_confirm(env, woken) -> None:
    db, channel = env
    ingest_inbound_event(db, channel, _fr_payload(request_id="wx_biz_req_888"))
    row = db.scalar(select(IpadFriendRequest))
    assert row is not None

    # 1) 认领后立即销毁 row.credentials，置 submitted，max_attempts=1
    _ch, row, job = friend_requests.accept(db, channel.tenant_id, channel.id, row.id)
    db.commit()
    assert row.credentials is None
    assert row.status == "submitted"
    assert row.claimed_at is not None
    assert job.max_attempts == 1
    assert job.related_type == friend_requests.RELATED_TYPE

    # 不可二次同意
    with pytest.raises(friend_requests.FriendRequestActionError) as exc_dup:
        friend_requests.accept(db, channel.tenant_id, channel.id, row.id)
    assert exc_dup.value.status_code == 409

    # 2) claim_commands 原子领取：发往手机的命令含完整凭据且业务 request_id 与信封 request_id 严格分离；
    #    但库内 job.payload_json 立刻被擦除，零明文残留！
    commands = service.claim_commands(db, channel, IDENTITY, limit=5)
    assert len(commands) == 1
    cmd = commands[0]
    assert cmd["command_name"] == "accept_friend_request"
    assert cmd["request_id"].startswith("cmd_")
    assert cmd["args"]["encrypt_username"] == SECRET_V1
    assert cmd["args"]["ticket"] == SECRET_V2
    assert cmd["args"]["scene"] == 3
    assert cmd["args"]["request_id"] == "wx_biz_req_888"
    assert cmd["args"]["request_id"] != cmd["request_id"]

    db.refresh(job)
    assert SECRET_V1 not in (job.payload_json or "")
    assert SECRET_V2 not in (job.payload_json or "")
    assert parse_job_payload(job)["command"]["request_id"] == cmd["request_id"]

    # 3) 手机回报成功 -> confirmed + 自动入队 friends_all + 唤醒 + 擦除 result_json 明文
    ack = service.accept_command_result(
        db,
        channel,
        {
            **IDENTITY,
            "request_id": cmd["request_id"],
            "ok": True,
            "result": {"ok": True, "encrypt_username": SECRET_V1, "ticket": SECRET_V2},
        },
    )
    assert ack["status"] == "completed"
    db.refresh(row)
    db.refresh(job)
    assert row.status == "confirmed"
    assert SECRET_V1 not in (job.result_json or "")
    assert SECRET_V2 not in (job.result_json or "")

    # operation_feedback 中文摘要
    fb = build_operation_status(db, channel, [job.id])
    assert fb["done"] is True and fb["successful"] == 1
    assert fb["summary"] == "好友请求处理完成，已通过申请"

    # 自动入队 friends_all 并唤醒手机
    sync_jobs = [
        j
        for j in db.scalars(select(TaskJob).where(TaskJob.job_type == service.JOB_TYPE)).all()
        if parse_job_payload(j).get("command", {}).get("type") == "friends_all"
    ]
    assert len(sync_jobs) == 1
    assert (int(channel.id), 1.0) in woken


def test_rejected_unknown_and_timeout_scrub_credentials(env) -> None:
    db, channel = env

    # 1) 明确业务拒绝 -> rejected
    ingest_inbound_event(db, channel, _fr_payload(ticket="ticket_rej_1", from_user="wxid_rej_1"))
    r_rej = db.scalar(select(IpadFriendRequest).where(IpadFriendRequest.applicant == "wxid_rej_1"))
    assert r_rej is not None
    _ch, r_rej, job_rej = friend_requests.accept(db, channel.tenant_id, channel.id, r_rej.id)
    db.commit()
    cmd_rej = service.claim_commands(db, channel, IDENTITY, limit=5)[0]
    ack_rej = service.accept_command_result(
        db,
        channel,
        {**IDENTITY, "request_id": cmd_rej["request_id"], "ok": False, "result": {"error_code": "TICKET_EXPIRED", "error": "申请已过期"}},
    )
    assert ack_rej["status"] == "failed"
    db.refresh(r_rej)
    assert r_rej.status == "rejected"

    # 2) 不明网络错误 -> unknown
    ingest_inbound_event(db, channel, _fr_payload(ticket="ticket_unk_2", from_user="wxid_unk_2"))
    r_unk = db.scalar(select(IpadFriendRequest).where(IpadFriendRequest.applicant == "wxid_unk_2"))
    assert r_unk is not None
    _ch, r_unk, job_unk = friend_requests.accept(db, channel.tenant_id, channel.id, r_unk.id)
    db.commit()
    cmd_unk = service.claim_commands(db, channel, IDENTITY, limit=5)[0]
    service.accept_command_result(
        db,
        channel,
        {**IDENTITY, "request_id": cmd_unk["request_id"], "ok": False, "result": {"error": "network timeout"}},
    )
    db.refresh(r_unk)
    assert r_unk.status == "unknown"

    # 3) 超时回收 -> 擦除 payload_json 明文并置 unknown
    ingest_inbound_event(db, channel, _fr_payload(ticket="ticket_to_3", from_user="wxid_to_3"))
    r_to = db.scalar(select(IpadFriendRequest).where(IpadFriendRequest.applicant == "wxid_to_3"))
    assert r_to is not None
    _ch, r_to, job_to = friend_requests.accept(db, channel.tenant_id, channel.id, r_to.id)
    job_to.status = "running"
    job_to.locked_at = now_shanghai() - timedelta(seconds=service.COMMAND_RUNNING_TIMEOUT_SECONDS + 30)
    db.commit()
    assert service.reap_stale_commands(db, channel) == 1
    db.commit()
    db.refresh(r_to)
    db.refresh(job_to)
    assert r_to.status == "unknown"
    assert "ticket_to_3" not in (job_to.payload_json or "")
    assert SECRET_V1 not in (job_to.payload_json or "")


# ---------- 3. Web 路由权限、CSRF、跨租户、离线/能力校验与统一页面 ----------

def test_web_routes_inbox_and_webridge_accept_permissions(provider_page_context) -> None:  # noqa: F811
    client, ids = provider_page_context
    with ids["factory"]() as db:
        ch_ok = Channel(
            tenant_id=ids["alpha"],
            bot_id=ids["bot"],
            name="微桥正常号",
            channel_type="wechat_webridge",
            is_enabled=True,
            runtime_info_json=_runtime(online=True),
        )
        ch_offline = Channel(
            tenant_id=ids["alpha"],
            bot_id=ids["bot"],
            name="微桥离线号",
            channel_type="wechat_webridge",
            is_enabled=True,
            runtime_info_json=_runtime(online=False),
        )
        ch_nocap = Channel(
            tenant_id=ids["alpha"],
            bot_id=ids["bot"],
            name="微桥无能力号",
            channel_type="wechat_webridge",
            is_enabled=True,
            runtime_info_json=_runtime(online=True, capabilities=["friends_all"]),
        )
        db.add_all([ch_ok, ch_offline, ch_nocap])
        db.commit()

        with tenant_scope(ids["alpha"]):
            r_ok = friend_requests.receive(db, ch_ok, _fr_payload(ticket="web_tk_1", from_user="wxid_web_1", nick_name="网页申请1"))
            r_off = friend_requests.receive(db, ch_offline, _fr_payload(ticket="web_tk_2", from_user="wxid_web_2", nick_name="离线申请2"))
            r_nocap = friend_requests.receive(db, ch_nocap, _fr_payload(ticket="web_tk_3", from_user="wxid_web_3", nick_name="无能力申请3"))
            assert r_ok and r_off and r_nocap
            db.commit()
            cid_ok, cid_off, cid_nocap = int(ch_ok.id), int(ch_offline.id), int(ch_nocap.id)
            rid_ok, rid_off, rid_nocap = int(r_ok.id), int(r_off.id), int(r_nocap.id)

    admin_csrf = _login(client, "admin")

    # 1) GET /contacts/requests 展示微桥申请且无明文凭据
    resp_list = client.get("/contacts/requests")
    assert resp_list.status_code == 200
    assert "网页申请1" in resp_list.text
    assert SECRET_V1 not in resp_list.text
    assert "web_tk_1" not in resp_list.text

    # 2) 缺 CSRF 拒绝 403
    assert client.post(
        f"/channels/{cid_ok}/wechat-webridge/requests/{rid_ok}/accept",
        headers={"X-Requested-With": "fetch"},
    ).status_code == 403

    # 3) 离线与缺能力拒绝 400
    assert client.post(
        f"/channels/{cid_off}/wechat-webridge/requests/{rid_off}/accept",
        headers={"X-Requested-With": "fetch", "X-CSRF-Token": admin_csrf},
    ).status_code == 400
    assert client.post(
        f"/channels/{cid_nocap}/wechat-webridge/requests/{rid_nocap}/accept",
        headers={"X-Requested-With": "fetch", "X-CSRF-Token": admin_csrf},
    ).status_code == 400

    # 4) 正常同意入队 + 返回进度 JSON + 写审计日志
    with patch.object(wakeup, "notify"):
        r_acc = client.post(
            f"/channels/{cid_ok}/wechat-webridge/requests/{rid_ok}/accept",
            headers={"X-Requested-With": "fetch", "X-CSRF-Token": admin_csrf},
        )
    assert r_acc.status_code == 200
    body = r_acc.json()
    assert body["ok"] is True and body["status_url"].startswith(f"/channels/{cid_ok}/operations/status?job_ids=")

    with ids["factory"]() as db:
        audits = db.scalars(
            select(AuditLog).where(AuditLog.action == "channel.wechat-webridge.friend-request")
        ).all()
        assert len(audits) >= 3  # 2 次拒绝 + 1 次成功

    # 5) readonly 角色拒绝 403
    ro_csrf = _login(client, "readonly")
    assert client.post(
        f"/channels/{cid_ok}/wechat-webridge/requests/{rid_ok}/accept",
        headers={"X-Requested-With": "fetch", "X-CSRF-Token": ro_csrf},
    ).status_code == 403

    # 6) 跨租户拒绝 404
    with ids["factory"]() as db:
        with tenant_scope(ids["beta"]):
            with pytest.raises(friend_requests.FriendRequestActionError) as exc_cross:
                friend_requests.accept(db, ids["beta"], cid_ok, rid_ok)
            assert exc_cross.value.status_code == 404

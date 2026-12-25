"""微桥 8080 后台入群邀请收件箱与同意加群全链路回归测试。

覆盖：
1. 入站 CDATA 清洗、私聊 49/5 + addchatroombyinvite 精确过滤、脱敏（无原始 URL/ticket 落库）、幂等去重；
2. 命令参数契约（严格 {"message_id": "<uint64 str>"}、max_attempts=1）与原子防并发认领；
3. 全状态机流转（ready / accepted / joined / already_joined / restricted / failed / unknown / 超时 / warning / can_accept=false）与 groups_all 联动；
4. operation_feedback 中文标签与完成摘要；
5. Web 路由（租户隔离、角色权限、CSRF、停用渠道、账号切换、未声明能力、审计日志与模板上下文契约）；
6. Alembic 迁移 20261225_0053 升级与回滚校验（SQLite + MariaDB DDL 编译校验）。
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("LOG_DIR", tempfile.mkdtemp(prefix="webridge-group-invitations-logs-"))

import pytest
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.dialects import mysql

from app.core.tenant_context import tenant_scope
from app.core.time import now_shanghai
from app.models.entities import (
    AuditLog,
    Bot,
    Channel,
    Chatroom,
    TaskJob,
    WebridgeGroupInvitation,
    WorkWechatContact,
)
from app.services.channel_adapters.wechat_webridge import WechatWeBridgeAdapter
from app.services.channel_events import ingest_inbound_event
from app.services.operation_feedback import build_operation_status
from app.services.task_queue import parse_job_payload
from app.services.wechat_webridge import group_invitations, service, wakeup
from app.web.chatrooms import group_invitations as web_group_invitations
from tests.test_ai_chat import _session
from tests.test_ai_dispatch import _seed
from test_provider_node_pages import _login, provider_page_context  # noqa: F401

OWNER_ACCOUNT = "wxid_bot_owner"
IDENTITY = {
    "device_id": "dev_8080",
    "session_id": "sess_8080",
    "account_id": OWNER_ACCOUNT,
}
INVITE_URL = "https://support.weixin.qq.com/cgi-bin/mmsupport-bin/addchatroombyinvite?ticket=SECRET_TICKET_XYZ"


def _make_runtime(*, account_id: str = OWNER_ACCOUNT, online: bool = True, capabilities: list[str] | None = None) -> str:
    caps = (
        ["get_group_invitation", "accept_group_invitation", "groups_all"]
        if capabilities is None
        else capabilities
    )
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


def _invite_payload(
    *,
    message_id: str = "7890123456789012345",
    sender_id: str = "wxid_inviter_1",
    sender_name: str = "老王",
    chat_id: str = "wxid_inviter_1",
    is_group: bool = False,
    raw_message_type: int = 49,
    app_msg_type: int = 5,
    msg_type: str = "app",
    msg_subtype: str = "link",
    title: str = "<![CDATA[邀请你加入群聊]]>",
    desc: str = "<![CDATA[“老王”邀请你加入群聊测试交流群，进入可查看详情。]]>",
    url: str = f"<![CDATA[{INVITE_URL}]]>",
    event_id: str | None = None,
) -> dict:
    body = {
        "message_id": message_id,
        "chat_id": chat_id,
        "from": sender_id,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "is_group": is_group,
        "msg_type": msg_type,
        "msg_subtype": msg_subtype,
        "raw_message_type": raw_message_type,
        "app_msg_type": app_msg_type,
        "app_msg_title": title,
        "app_msg_desc": desc,
        "app_msg_url": url,
        "content": f"<msg><appmsg><title>{title}</title><des>{desc}</des><type>{app_msg_type}</type><url>{url}</url></appmsg></msg>",
        "create_time": int(now_shanghai().timestamp()),
    }
    return {
        "event_id": event_id or f"evt_{message_id}",
        "event_name": "message",
        "account_id": OWNER_ACCOUNT,
        "body": body,
    }


@pytest.fixture()
def env():
    db = _session()
    channel = _seed(db)
    channel.runtime_info_json = _make_runtime()
    db.commit()
    with tenant_scope(channel.tenant_id):
        yield db, channel


@pytest.fixture()
def woken():
    calls: list[tuple[int, float]] = []
    with patch.object(wakeup, "notify", lambda channel_id, delay=0.0: calls.append((channel_id, delay))):
        yield calls


# ---------- 1. 入站解析、CDATA 清洗、过滤、脱敏与幂等 ----------

def test_adapter_strips_cdata_and_extracts_app_msg_fields(env) -> None:
    _db, channel = env
    adapter = WechatWeBridgeAdapter()
    normalized = adapter.normalize_inbound_payload(channel, _invite_payload())
    details = normalized["details"]
    assert details["app_msg_type"] == 5
    assert details["app_msg_title"] == "邀请你加入群聊"
    assert details["app_msg_desc"] == "“老王”邀请你加入群聊测试交流群，进入可查看详情。"
    assert details["media"]["app_msg_url"] == INVITE_URL


def test_inbound_capture_filters_deduplicates_and_strips_ticket(env) -> None:
    db, channel = env
    # 1) 正常私聊入群邀请 -> 落库且不存原始 URL/ticket
    ingest_inbound_event(db, channel, _invite_payload(message_id="123456789012345"))
    rows = db.scalars(select(WebridgeGroupInvitation)).all()
    assert len(rows) == 1
    row = rows[0]
    assert row.message_id == "123456789012345"
    assert row.owner_account_id == OWNER_ACCOUNT
    assert row.inviter_external_id == "wxid_inviter_1"
    assert row.inviter_name == "老王"
    assert row.card_title == "邀请你加入群聊"
    assert "测试交流群" in row.card_desc
    assert row.status == "pending"
    assert row.url_digest and len(row.url_digest) == 64
    # 确保模型字段里不包含任何原始 URL 或 ticket
    row_dump = json.dumps(
        {c.name: str(getattr(row, c.name)) for c in WebridgeGroupInvitation.__table__.columns},
        ensure_ascii=False,
    )
    assert "SECRET_TICKET_XYZ" not in row_dump
    assert "addchatroombyinvite" not in row_dump

    # 2) 重复投递（不同 event_id，相同 message_id）幂等去重
    ingest_inbound_event(db, channel, _invite_payload(message_id="123456789012345", event_id="evt_dup_2"))
    assert len(db.scalars(select(WebridgeGroupInvitation)).all()) == 1

    # 3) 群聊消息忽略
    ingest_inbound_event(
        db,
        channel,
        _invite_payload(message_id="223456789012345", chat_id="10001@chatroom", is_group=True),
    )
    # 4) 自发消息忽略
    ingest_inbound_event(
        db,
        channel,
        _invite_payload(message_id="323456789012345", sender_id=OWNER_ACCOUNT, chat_id="wxid_other"),
    )
    # 5) 非微信入群邀请 URL 忽略（包括非 https、非官方 host、路径不匹配）
    for idx, bad_url in enumerate(
        (
            "http://support.weixin.qq.com/cgi-bin/mmsupport-bin/addchatroombyinvite?ticket=a",
            "https://evil.example.com/cgi-bin/mmsupport-bin/addchatroombyinvite?ticket=a",
            "https://support.weixin.qq.com/cgi-bin/mmsupport-bin/other?ticket=a",
        ),
        start=4,
    ):
        ingest_inbound_event(
            db,
            channel,
            _invite_payload(message_id=f"{idx}23456789012345", url=f"<![CDATA[{bad_url}]]>"),
        )
    # 6) 非法 message_id 忽略（前导零、非数字、超过 uint64）
    for idx, bad_id in enumerate(("012345", "msg_abc", "18446744073709551616"), start=10):
        ingest_inbound_event(
            db,
            channel,
            _invite_payload(message_id=bad_id, event_id=f"evt_bad_{idx}"),
        )
    assert len(db.scalars(select(WebridgeGroupInvitation)).all()) == 1


# ---------- 2. 命令参数契约与全状态机流转 ----------

def _seed_invitation(db, channel, message_id: str = "900000000000000001") -> WebridgeGroupInvitation:
    row = WebridgeGroupInvitation(
        tenant_id=channel.tenant_id,
        channel_id=channel.id,
        owner_account_id=OWNER_ACCOUNT,
        message_id=message_id,
        inviter_external_id="wxid_inviter",
        inviter_name="邀请人",
        card_title="邀请你加入群聊",
        card_desc="邀请你加入研发群",
        status="pending",
    )
    db.add(row)
    db.commit()
    return row


def _claim_and_reply(db, channel, job: TaskJob, *, ok: bool, result: dict):
    commands = service.claim_commands(db, channel, IDENTITY, limit=5)
    assert any(cmd["request_id"] == parse_job_payload(job)["command"]["request_id"] for cmd in commands)
    req_id = parse_job_payload(job)["command"]["request_id"]
    return service.accept_command_result(
        db,
        channel,
        {**IDENTITY, "request_id": req_id, "ok": ok, "result": result},
    )


def test_command_contract_and_joined_triggers_group_sync(env, woken) -> None:
    db, channel = env
    row = _seed_invitation(db, channel, "900000000000000011")

    # 1) 发起查询：严格仅传 {"message_id": "<str>"} 且 max_attempts=1
    _ch, row, q_job = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=row.id, action="query"
    )
    db.commit()
    assert row.status == "querying"
    assert q_job.max_attempts == 1
    assert q_job.related_type == group_invitations.RELATED_TYPE
    q_cmd = parse_job_payload(q_job)["command"]
    assert q_cmd["type"] == "get_group_invitation"
    assert q_cmd["params"] == {"message_id": "900000000000000011"}
    assert type(q_cmd["params"]["message_id"]) is str

    # 返回 ready + 普通 warning（不得误判失败/受限）
    ack = _claim_and_reply(
        db,
        channel,
        q_job,
        ok=True,
        result={
            "ok": True,
            "status": "ready",
            "room_name": "核心研发群",
            "member_count": 42,
            "warning": "为维护微信平台绿色网络环境，请谨慎加入陌生群聊",
            "invite_url": INVITE_URL,  # 验证结果脱敏
        },
    )
    assert ack["status"] == "completed"
    db.refresh(row)
    assert row.status == "ready"
    assert row.room_name == "核心研发群"
    assert row.member_count == 42
    assert "绿色网络环境" in (row.warning or "")
    assert "SECRET_TICKET_XYZ" not in (q_job.result_json or "")

    # 校验 operation_feedback 文案
    fb = build_operation_status(db, channel, [q_job.id])
    assert fb["done"] is True and fb["successful"] == 1
    assert "核心研发群" in fb["summary"]

    # 2) 发起同意加群：joined + membership_verified=True + can_accept=False（不得误判拒绝）
    _ch, row, a_job = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=row.id, action="accept"
    )
    db.commit()
    assert row.status == "accepting"
    assert a_job.max_attempts == 1
    a_cmd = parse_job_payload(a_job)["command"]
    assert a_cmd["type"] == "accept_group_invitation"
    assert a_cmd["params"] == {"message_id": "900000000000000011"}

    ack2 = _claim_and_reply(
        db,
        channel,
        a_job,
        ok=True,
        result={
            "ok": True,
            "status": "joined",
            "membership_verified": True,
            "can_accept": False,
            "room_id": "55555555@chatroom",
            "room_name": "核心研发群",
            "member_count": 43,
        },
    )
    assert ack2["status"] == "completed"
    db.refresh(row)
    assert row.status == "joined"
    assert row.membership_verified is True
    assert row.room_id == "55555555@chatroom"
    assert row.accepted_at is not None

    # 自动入队 groups_all 并唤醒手机
    sync_jobs = [
        j
        for j in db.scalars(select(TaskJob).where(TaskJob.job_type == service.JOB_TYPE)).all()
        if parse_job_payload(j).get("command", {}).get("type") == "groups_all"
    ]
    assert len(sync_jobs) == 1
    assert (int(channel.id), 1.0) in woken

    # already_joined 同样触发同步
    row2 = _seed_invitation(db, channel, "900000000000000012")
    _ch, row2, a_job2 = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=row2.id, action="accept"
    )
    db.commit()
    _claim_and_reply(
        db,
        channel,
        a_job2,
        ok=True,
        result={"ok": True, "status": "already_joined", "room_id": "66666666@chatroom", "can_accept": False},
    )
    db.refresh(row2)
    assert row2.status == "already_joined"
    assert row2.room_id == "66666666@chatroom"


def test_accepted_unknown_restricted_failed_and_timeout_state_machine(env) -> None:
    db, channel = env

    # 1) accepted 禁止再次同意，仅允许刷新状态
    r_acc = _seed_invitation(db, channel, "900000000000000021")
    _ch, r_acc, job_acc = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_acc.id, action="accept"
    )
    db.commit()
    _claim_and_reply(
        db,
        channel,
        job_acc,
        ok=True,
        result={"ok": True, "status": "accepted", "membership_verified": False, "can_accept": False},
    )
    db.refresh(r_acc)
    assert r_acc.status == "accepted"
    assert r_acc.request_submitted is True
    with pytest.raises(group_invitations.InvitationActionError) as exc_info:
        group_invitations.enqueue_invitation_action(
            db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_acc.id, action="accept"
        )
    assert exc_info.value.status_code == 409
    # 允许刷新查询
    _ch, r_acc, q_after_acc = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_acc.id, action="query"
    )
    db.commit()
    assert q_after_acc.id > 0

    # 2) restricted 保留 restriction_code 与错误说明
    r_res = _seed_invitation(db, channel, "900000000000000022")
    _ch, r_res, job_res = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_res.id, action="query"
    )
    db.commit()
    ack_res = _claim_and_reply(
        db,
        channel,
        job_res,
        ok=False,
        result={"ok": False, "status": "restricted", "restriction_code": "GROUP_OWNER_CONFIRM", "error": "需群主确认"},
    )
    assert ack_res["status"] == "failed"
    db.refresh(r_res)
    assert r_res.status == "restricted"
    assert r_res.restriction_code == "GROUP_OWNER_CONFIRM"
    assert r_res.error_message == "需群主确认"

    # 3) failed(终态码 MESSAGE_CONTEXT_NOT_FOUND) 禁止再次查询或同意
    r_exp = _seed_invitation(db, channel, "900000000000000023")
    _ch, r_exp, job_exp = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_exp.id, action="query"
    )
    db.commit()
    _claim_and_reply(
        db,
        channel,
        job_exp,
        ok=False,
        result={"ok": False, "status": "failed", "error_code": "MESSAGE_CONTEXT_NOT_FOUND", "error": "消息已超出缓存窗口"},
    )
    db.refresh(r_exp)
    assert r_exp.status == "failed"
    assert r_exp.error_code == "MESSAGE_CONTEXT_NOT_FOUND"
    with pytest.raises(group_invitations.InvitationActionError) as exc_exp:
        group_invitations.enqueue_invitation_action(
            db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_exp.id, action="accept"
        )
    assert exc_exp.value.status_code == 409

    # 4) accept 超时回收 -> 置 unknown 且禁止再次同意，仅允许刷新状态
    r_to = _seed_invitation(db, channel, "900000000000000024")
    _ch, r_to, job_to = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_to.id, action="accept"
    )
    job_to.status = "running"
    job_to.locked_at = now_shanghai() - timedelta(seconds=service.COMMAND_RUNNING_TIMEOUT_SECONDS + 30)
    db.commit()
    reaped = service.reap_stale_commands(db, channel)
    db.commit()
    assert reaped == 1
    db.refresh(r_to)
    assert r_to.status == "unknown"
    assert r_to.request_submitted is True
    assert r_to.active_job_id is None
    with pytest.raises(group_invitations.InvitationActionError) as exc_to:
        group_invitations.enqueue_invitation_action(
            db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_to.id, action="accept"
        )
    assert exc_to.value.status_code == 409


def test_p1_unknown_status_and_submitted_refresh_failure_preserve_state(env) -> None:
    db, channel = env

    # P1-1a: status="unknown" + ok=False + RESULT_UNKNOWN 不得误写为 failed
    r_unk = _seed_invitation(db, channel, "900000000000000031")
    _ch, r_unk, job_unk = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_unk.id, action="accept"
    )
    db.commit()
    ack_unk = _claim_and_reply(
        db,
        channel,
        job_unk,
        ok=False,
        result={
            "ok": False,
            "status": "unknown",
            "request_submitted": True,
            "error_code": "RESULT_UNKNOWN",
            "error": "提交后核实超时",
        },
    )
    assert ack_unk["status"] == "failed"
    db.refresh(r_unk)
    assert r_unk.status == "unknown"
    assert r_unk.request_submitted is True
    assert r_unk.error_code == "RESULT_UNKNOWN"
    with pytest.raises(group_invitations.InvitationActionError) as exc_unk:
        group_invitations.enqueue_invitation_action(
            db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_unk.id, action="accept"
        )
    assert exc_unk.value.status_code == 409

    # P1-1b: accept 收到非明确前置拒绝/失败的外层异常，保守置 unknown + request_submitted=True
    r_err = _seed_invitation(db, channel, "900000000000000032")
    _ch, r_err, job_err = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_err.id, action="accept"
    )
    db.commit()
    _claim_and_reply(db, channel, job_err, ok=False, result={"error": "upstream connection reset"})
    db.refresh(r_err)
    assert r_err.status == "unknown"
    assert r_err.request_submitted is True
    with pytest.raises(group_invitations.InvitationActionError) as exc_err:
        group_invitations.enqueue_invitation_action(
            db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_err.id, action="accept"
        )
    assert exc_err.value.status_code == 409

    # P1-1c: 已提交态（accepted / unknown）刷新状态失败时，保留原已提交态，绝不降级为 failed
    r_acc = _seed_invitation(db, channel, "900000000000000033")
    r_acc.status = "accepted"
    r_acc.request_submitted = True
    r_acc.accepted_at = now_shanghai()
    db.commit()
    _ch, r_acc, q_acc = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_acc.id, action="query"
    )
    db.commit()
    _claim_and_reply(db, channel, q_acc, ok=False, result={"ok": False, "status": "failed", "error": "临时网络抖动"})
    db.refresh(r_acc)
    assert r_acc.status == "accepted"
    assert r_acc.request_submitted is True
    assert r_acc.error_message == "临时网络抖动"

    _ch, r_unk, q_unk = group_invitations.enqueue_invitation_action(
        db, tenant_id=channel.tenant_id, channel_id=channel.id, invitation_id=r_unk.id, action="query"
    )
    db.commit()
    _claim_and_reply(db, channel, q_unk, ok=False, result={"ok": False, "status": "failed", "error": "查询超时"})
    db.refresh(r_unk)
    assert r_unk.status == "unknown"
    assert r_unk.request_submitted is True
    assert r_unk.error_message == "查询超时"


def test_p1_offline_inbox_reaps_stale_and_e2e_templates_render(provider_page_context) -> None:  # noqa: F811
    client, ids = provider_page_context
    with ids["factory"]() as db:
        ch_online = Channel(
            tenant_id=ids["alpha"],
            bot_id=ids["bot"],
            name="微桥在线号",
            channel_type="wechat_webridge",
            is_enabled=True,
            runtime_info_json=_make_runtime(online=True),
        )
        ch_offline = Channel(
            tenant_id=ids["alpha"],
            bot_id=ids["bot"],
            name="微桥离线号",
            channel_type="wechat_webridge",
            is_enabled=True,
            runtime_info_json=_make_runtime(online=False),
        )
        db.add_all([ch_online, ch_offline])
        db.flush()

        inv_pending = WebridgeGroupInvitation(
            tenant_id=ids["alpha"],
            channel_id=ch_online.id,
            owner_account_id=OWNER_ACCOUNT,
            message_id="920000000000000001",
            inviter_external_id="wxid_e2e_1",
            inviter_name="小明",
            card_title="邀请你加入群聊",
            card_desc="小明邀请你加入联调群",
            status="pending",
        )
        inv_stale = WebridgeGroupInvitation(
            tenant_id=ids["alpha"],
            channel_id=ch_offline.id,
            owner_account_id=OWNER_ACCOUNT,
            message_id="920000000000000002",
            inviter_external_id="wxid_e2e_2",
            inviter_name="小红",
            card_title="邀请你加入群聊",
            card_desc="小红邀请你加入离线测试群",
            status="accepting",
            last_action="accept",
        )
        db.add_all([inv_pending, inv_stale])
        db.flush()

        stale_job = TaskJob(
            tenant_id=ids["alpha"],
            job_type=service.JOB_TYPE,
            status="running",
            priority=105,
            max_attempts=1,
            related_type=group_invitations.RELATED_TYPE,
            related_id=inv_stale.id,
            payload_json=json.dumps(
                {
                    "channel_id": int(ch_offline.id),
                    "command": {
                        "request_id": "cmd_stale_offline",
                        "type": "accept_group_invitation",
                        "params": {"message_id": inv_stale.message_id},
                    },
                }
            ),
            locked_at=now_shanghai() - timedelta(seconds=service.COMMAND_RUNNING_TIMEOUT_SECONDS + 30),
        )
        db.add(stale_job)
        db.flush()
        inv_stale.active_job_id = int(stale_job.id)
        db.commit()
        cid_online, inv_pending_id, inv_stale_id = int(ch_online.id), int(inv_pending.id), int(inv_stale.id)

    _login(client, "admin")

    # P1-2 + 端到端渲染：打开收件箱时自动回收离线渠道的超时 accepting 任务，并真实渲染前端模板
    r_inbox = client.get("/chatrooms/invitations")
    assert r_inbox.status_code == 200
    html_inbox = r_inbox.text
    assert "入群邀请" in html_inbox
    assert f"/channels/{cid_online}/wechat-webridge/invitations/{inv_pending_id}/accept" in html_inbox
    assert f"/channels/{cid_online}/wechat-webridge/invitations/{inv_pending_id}/query" in html_inbox
    assert "结果待核实" in html_inbox

    with ids["factory"]() as db:
        reloaded = db.get(WebridgeGroupInvitation, inv_stale_id)
        assert reloaded is not None
        assert reloaded.status == "unknown"
        assert reloaded.request_submitted is True
        assert reloaded.active_job_id is None

    # 群管理页入口与角标真实渲染
    r_rooms = client.get("/chatrooms")
    assert r_rooms.status_code == 200
    assert "/chatrooms/invitations" in r_rooms.text

    # 微桥后台页快捷入口真实渲染
    r_dash = client.get(f"/channels/{cid_online}/wechat-webridge")
    assert r_dash.status_code == 200
    assert f"/chatrooms/invitations?channel_id={cid_online}" in r_dash.text


# ---------- 3. Web 路由权限、CSRF、跨租户、账号切换与契约校验 ----------

def _csrf_token(client) -> str:
    resp = client.get("/chatrooms")
    html = resp.text
    marker = 'name="csrf-token" content="'
    start = html.index(marker) + len(marker)
    return html[start : html.index('"', start)]


def test_web_routes_permissions_csrf_tenant_and_context_contract(provider_page_context) -> None:  # noqa: F811
    client, ids = provider_page_context
    with ids["factory"]() as db:
        ch_alpha = Channel(
            tenant_id=ids["alpha"],
            bot_id=ids["bot"],
            name="微桥主号",
            channel_type="wechat_webridge",
            is_enabled=True,
            runtime_info_json=_make_runtime(),
        )
        ch_no_cap = Channel(
            tenant_id=ids["alpha"],
            bot_id=ids["bot"],
            name="微桥旧版",
            channel_type="wechat_webridge",
            is_enabled=True,
            runtime_info_json=_make_runtime(capabilities=["groups_all"]),
        )
        ch_disabled = Channel(
            tenant_id=ids["alpha"],
            bot_id=ids["bot"],
            name="微桥停用",
            channel_type="wechat_webridge",
            is_enabled=False,
            runtime_info_json=_make_runtime(),
        )
        db.add_all([ch_alpha, ch_no_cap, ch_disabled])
        db.flush()

        # 已同步的本地群，用于验证 chatroom_url 生成
        synced_room = Chatroom(
            tenant_id=ids["alpha"],
            bot_id=ids["bot"],
            channel_id=ch_alpha.id,
            external_id="888888@chatroom",
            name="已同步群",
            status="synced",
            is_active=True,
        )
        db.add(synced_room)
        db.flush()

        inv_ok = WebridgeGroupInvitation(
            tenant_id=ids["alpha"],
            channel_id=ch_alpha.id,
            owner_account_id=OWNER_ACCOUNT,
            message_id="910000000000000001",
            inviter_external_id="wxid_u1",
            inviter_name="张三",
            card_title="邀请你加入群聊",
            card_desc="张三邀请你加入群聊",
            status="pending",
        )
        inv_joined = WebridgeGroupInvitation(
            tenant_id=ids["alpha"],
            channel_id=ch_alpha.id,
            owner_account_id=OWNER_ACCOUNT,
            message_id="910000000000000002",
            inviter_external_id="wxid_u2",
            inviter_name="李四",
            card_title="邀请你加入群聊",
            card_desc="李四邀请你加入群聊",
            room_id="888888@chatroom",
            room_name="已同步群",
            status="joined",
            membership_verified=True,
        )
        inv_other_owner = WebridgeGroupInvitation(
            tenant_id=ids["alpha"],
            channel_id=ch_alpha.id,
            owner_account_id="wxid_old_account",
            message_id="910000000000000003",
            inviter_external_id="wxid_u3",
            card_title="旧账号邀请",
            status="pending",
        )
        inv_no_cap = WebridgeGroupInvitation(
            tenant_id=ids["alpha"],
            channel_id=ch_no_cap.id,
            owner_account_id=OWNER_ACCOUNT,
            message_id="910000000000000004",
            inviter_external_id="wxid_u4",
            card_title="旧版邀请",
            status="pending",
        )
        inv_disabled = WebridgeGroupInvitation(
            tenant_id=ids["alpha"],
            channel_id=ch_disabled.id,
            owner_account_id=OWNER_ACCOUNT,
            message_id="910000000000000005",
            inviter_external_id="wxid_u5",
            card_title="停用账号邀请",
            status="pending",
        )
        db.add_all([inv_ok, inv_joined, inv_other_owner, inv_no_cap, inv_disabled])
        db.commit()
        cid_alpha, cid_no_cap, cid_disabled = int(ch_alpha.id), int(ch_no_cap.id), int(ch_disabled.id)
        id_ok, id_other_owner, id_no_cap, id_disabled = (
            int(inv_ok.id),
            int(inv_other_owner.id),
            int(inv_no_cap.id),
            int(inv_disabled.id),
        )
        room_db_id = int(synced_room.id)

    _login(client, "admin")
    csrf = _csrf_token(client)

    # 1) 验证 GET /chatrooms/invitations 模板上下文严格满足契约（不依赖前端模板是否已落盘）
    captured: dict = {}

    def _capture_render(request, template_name, **ctx):
        captured["template_name"] = template_name
        captured["ctx"] = ctx
        from fastapi.responses import HTMLResponse

        return HTMLResponse("ok")

    with patch.object(web_group_invitations, "render", _capture_render):
        resp = client.get("/chatrooms/invitations")
    assert resp.status_code == 200
    assert captured["template_name"] == "group_invitations.html"
    ctx = captured["ctx"]
    assert ctx["page_title"] == "入群邀请"
    assert ctx["can_edit"] is True
    assert ctx["back_href"] == "/chatrooms"
    assert ctx["counts"]["total"] == 4  # 旧账号 owner 的记录被自动隔离
    assert ctx["counts"]["pending"] == 3
    assert ctx["counts"]["done"] == 1
    row_by_id = {r["id"]: r for r in ctx["rows"]}
    assert id_other_owner not in row_by_id
    assert row_by_id[id_ok]["can_query"] is True and row_by_id[id_ok]["can_accept"] is True
    assert row_by_id[id_no_cap]["can_accept"] is False
    assert row_by_id[id_disabled]["can_accept"] is False
    joined_row = next(r for r in ctx["rows"] if r["status"] == "joined")
    assert joined_row["chatroom_url"] == f"/channels/{cid_alpha}/chatrooms/{room_db_id}"

    # 2) 缺 CSRF 拒绝
    r_no_csrf = client.post(
        f"/channels/{cid_alpha}/wechat-webridge/invitations/{id_ok}/accept",
        headers={"X-Requested-With": "fetch"},
    )
    assert r_no_csrf.status_code == 403

    # 3) 账号切换（owner_account_id 不匹配）拒绝 404
    r_owner = client.post(
        f"/channels/{cid_alpha}/wechat-webridge/invitations/{id_other_owner}/accept",
        headers={"X-Requested-With": "fetch", "X-CSRF-Token": csrf},
    )
    assert r_owner.status_code == 404

    # 4) 设备未声明能力拒绝 400
    r_cap = client.post(
        f"/channels/{cid_no_cap}/wechat-webridge/invitations/{id_no_cap}/accept",
        headers={"X-Requested-With": "fetch", "X-CSRF-Token": csrf},
    )
    assert r_cap.status_code == 400

    # 5) 停用渠道拒绝 400
    r_dis = client.post(
        f"/channels/{cid_disabled}/wechat-webridge/invitations/{id_disabled}/accept",
        headers={"X-Requested-With": "fetch", "X-CSRF-Token": csrf},
    )
    assert r_dis.status_code == 400

    # 6) 正常同意加群入队 + 返回进度 JSON + 记审计日志
    with patch.object(wakeup, "notify"):
        r_ok = client.post(
            f"/channels/{cid_alpha}/wechat-webridge/invitations/{id_ok}/accept",
            headers={"X-Requested-With": "fetch", "X-CSRF-Token": csrf},
        )
    assert r_ok.status_code == 200
    data = r_ok.json()
    assert data["ok"] is True and data["status_url"].startswith(f"/channels/{cid_alpha}/operations/status?job_ids=")

    with ids["factory"]() as db:
        audits = db.scalars(
            select(AuditLog).where(AuditLog.action == "channel.wechat-webridge.group-invitation-accept")
        ).all()
        assert len(audits) >= 4  # 3 次拒绝 + 1 次成功

    # 7) readonly 角色无权发起操作（403）
    readonly_csrf = _login(client, "readonly")
    r_ro = client.post(
        f"/channels/{cid_alpha}/wechat-webridge/invitations/{id_ok}/query",
        headers={"X-Requested-With": "fetch", "X-CSRF-Token": readonly_csrf},
    )
    assert r_ro.status_code == 403

    # 8) 跨租户拒绝（beta 租户操作 alpha 租户的邀请）
    with ids["factory"]() as db:
        with tenant_scope(ids["beta"]):
            with pytest.raises(group_invitations.InvitationActionError) as exc_cross:
                group_invitations.enqueue_invitation_action(
                    db,
                    tenant_id=ids["beta"],
                    channel_id=cid_alpha,
                    invitation_id=id_ok,
                    action="query",
                )
            assert exc_cross.value.status_code == 404


# ---------- 4. Alembic 迁移校验（SQLite 实际升级回滚 + MariaDB DDL 编译） ----------

def test_alembic_migration_20261225_0053_sqlite_and_mariadb_ddl(tmp_path: Path, monkeypatch) -> None:
    db_file = tmp_path / "mig_test.db"
    db_url = f"sqlite:///{db_file}"
    monkeypatch.setenv("DATABASE_URL", db_url)
    repo_root = Path(__file__).resolve().parents[1]
    cfg = Config(str(repo_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    command.upgrade(cfg, "20261225_0053")
    engine = create_engine(db_url)
    insp = inspect(engine)
    assert "webridge_group_invitations" in insp.get_table_names()
    cols = {c["name"] for c in insp.get_columns("webridge_group_invitations")}
    assert {"tenant_id", "channel_id", "owner_account_id", "message_id", "status", "request_submitted", "membership_verified"}.issubset(cols)
    assert "invite_url" not in cols and "ticket" not in cols
    uqs = {u["name"] for u in insp.get_unique_constraints("webridge_group_invitations")}
    assert "uq_webridge_group_inv_msg" in uqs

    command.downgrade(cfg, "20261204_0051")
    insp2 = inspect(engine)
    assert "webridge_group_invitations" not in insp2.get_table_names()
    engine.dispose()

    # MariaDB/MySQL 离线方言编译校验，确保无 SQLite 专属语法
    import importlib.util

    mig_path = repo_root / "migrations/versions/20261225_0053_webridge_group_invitations.py"
    spec = importlib.util.spec_from_file_location("mig_0053", mig_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    sql_lines: list[str] = []
    ctx = MigrationContext.configure(
        dialect_name="mysql",
        opts={"as_sql": True, "output_buffer": None, "literal_binds": True},
    )
    # 使用 Operations 绑定 mock mysql dialect 验证 upgrade/downgrade 可无错编译
    from io import StringIO

    buf = StringIO()
    ctx = MigrationContext.configure(
        dialect=mysql.dialect(),
        opts={"as_sql": True, "output_buffer": buf},
    )
    with Operations.context(ctx):
        mod.upgrade()
        mod.downgrade()
    ddl = buf.getvalue()
    assert "CREATE TABLE webridge_group_invitations" in ddl
    assert "uq_webridge_group_inv_msg" in ddl
    assert "DROP TABLE webridge_group_invitations" in ddl


# ---------- 5. UX 完善契约：disabled_reason、消息中心卡片脱敏与 /chatrooms 二级导航 ----------

def test_disabled_reason_priority_covers_all_states(env) -> None:
    db, channel = env
    row = _seed_invitation(db, channel, "930000000000000001")

    # 1) 可同意或进行中/已入群 -> 空串
    assert group_invitations.invitation_disabled_reason(
        row, can_edit=True, enabled=True, has_owner=True, online=True, supports_accept=True, can_accept=True
    ) == ""
    for st in ("querying", "accepting", "joined", "already_joined"):
        row.status = st
        assert group_invitations.invitation_disabled_reason(
            row, can_edit=False, enabled=False, has_owner=False, online=False, supports_accept=False, can_accept=False
        ) == ""

    # 2) 只读优先于停用/离线
    row.status = "pending"
    assert group_invitations.invitation_disabled_reason(
        row, can_edit=False, enabled=False, has_owner=False, online=False, supports_accept=False, can_accept=False
    ) == "当前为只读权限，无操作权限"
    # 3) 停用优先于离线
    assert group_invitations.invitation_disabled_reason(
        row, can_edit=True, enabled=False, has_owner=False, online=False, supports_accept=False, can_accept=False
    ) == "微桥账号已停用"
    # 4) 离线 / 未注册
    assert group_invitations.invitation_disabled_reason(
        row, can_edit=True, enabled=True, has_owner=True, online=False, supports_accept=False, can_accept=False
    ) == "微桥设备当前离线，请恢复连接后再试"
    # 5) 缺能力
    assert group_invitations.invitation_disabled_reason(
        row, can_edit=True, enabled=True, has_owner=True, online=True, supports_accept=False, can_accept=False
    ) == "微桥版本暂不支持远程同意，请升级重连"
    # 6) 已提交待核实（accepted / unknown）
    row.status = "accepted"
    row.request_submitted = True
    assert group_invitations.invitation_disabled_reason(
        row, can_edit=True, enabled=True, has_owner=True, online=True, supports_accept=True, can_accept=False
    ) == "已发起同意，请点击刷新状态核实"
    # 7) 受限
    row.status = "restricted"
    row.request_submitted = False
    row.restriction_code = "GROUP_OWNER_CONFIRM"
    row.error_message = None
    assert group_invitations.invitation_disabled_reason(
        row, can_edit=True, enabled=True, has_owner=True, online=True, supports_accept=True, can_accept=False
    ) == "受限：GROUP_OWNER_CONFIRM"
    row.error_message = "需群主确认"
    assert group_invitations.invitation_disabled_reason(
        row, can_edit=True, enabled=True, has_owner=True, online=True, supports_accept=True, can_accept=False
    ) == "需群主确认"
    # 8) 终态失败（含缓存超窗兜底）
    row.status = "failed"
    row.error_code = "MESSAGE_CONTEXT_NOT_FOUND"
    row.error_message = None
    assert group_invitations.invitation_disabled_reason(
        row, can_edit=True, enabled=True, has_owner=True, online=True, supports_accept=True, can_accept=False
    ) == "原消息已超出手机缓存窗口"


def test_messages_center_group_invitation_card_redaction_and_version_sync(env) -> None:
    from app.models.entities import Conversation, Message
    from app.web.messages.routes import load_conversation_messages

    db, channel = env
    conv = Conversation(
        tenant_id=channel.tenant_id,
        bot_id=channel.bot_id,
        channel_id=channel.id,
        channel_type="wechat_webridge",
        external_id="wxid_friend_msg_test",
        title="老朋友",
        chat_type="direct",
    )
    db.add(conv)
    db.flush()

    inv = _seed_invitation(db, channel, "930000000000000011")
    xml_linked = (
        "<msg><appmsg><title><![CDATA[邀请你加入群聊]]></title>"
        "<des><![CDATA[老朋友邀请你加入测试群]]></des><type>5</type>"
        f"<url><![CDATA[{INVITE_URL}]]></url></appmsg></msg>"
    )
    xml_untracked = (
        "<msg><appmsg><title><![CDATA[邀请你加入群聊]]></title>"
        "<des><![CDATA[历史未入库邀请]]></des><type>5</type>"
        "<url><![CDATA[https://support.weixin.qq.com/cgi-bin/mmsupport-bin/addchatroombyinvite?ticket=HIST_SECRET_999]]></url></appmsg></msg>"
    )
    m_linked = Message(
        tenant_id=channel.tenant_id,
        conversation_id=conv.id,
        direction="in",
        sender_id="wxid_friend_msg_test",
        sender_name="老朋友",
        content=xml_linked,
        message_type="link",
        external_message_id="930000000000000011",
        status="received",
    )
    m_untracked = Message(
        tenant_id=channel.tenant_id,
        conversation_id=conv.id,
        direction="in",
        sender_id="wxid_friend_msg_test",
        sender_name="老朋友",
        content=xml_untracked,
        message_type="link",
        external_message_id="930000000000000099",
        status="received",
    )
    db.add_all([m_linked, m_untracked])
    db.commit()

    page = load_conversation_messages(db, conv.id, can_edit=True)
    v_linked = page["views"][int(m_linked.id)]
    assert v_linked["kind"] == "group_invitation"
    assert "url" not in v_linked
    assert "SECRET_TICKET_XYZ" not in json.dumps(v_linked, ensure_ascii=False)
    assert v_linked["invitation"]["linked"] is True
    assert v_linked["invitation"]["can_accept"] is True
    assert v_linked["invitation"]["accept_url"] == f"/channels/{channel.id}/wechat-webridge/invitations/{inv.id}/accept"
    version_before = v_linked["version"]

    # 未入库历史邀请链接同样强制降级并脱敏
    v_untracked = page["views"][int(m_untracked.id)]
    assert v_untracked["kind"] == "group_invitation"
    assert "url" not in v_untracked
    assert "HIST_SECRET_999" not in json.dumps(v_untracked, ensure_ascii=False)
    assert v_untracked["invitation"]["linked"] is False
    assert v_untracked["invitation"]["status"] == "untracked"
    assert v_untracked["invitation"]["can_accept"] is False

    # 只读权限不可点并带中文原因
    page_ro = load_conversation_messages(db, conv.id, can_edit=False)
    assert page_ro["views"][int(m_linked.id)]["invitation"]["can_accept"] is False
    assert page_ro["views"][int(m_linked.id)]["invitation"]["disabled_reason"] == "当前为只读权限，无操作权限"

    # 状态变更后 view["version"] 必须变化，供消息中心 2.5s sync_ids 轮询原位刷新
    inv.status = "joined"
    inv.room_id = "777777@chatroom"
    inv.room_name = "新同步群"
    inv.membership_verified = True
    room = Chatroom(
        tenant_id=channel.tenant_id,
        bot_id=channel.bot_id,
        channel_id=channel.id,
        external_id="777777@chatroom",
        name="新同步群",
        status="synced",
        is_active=True,
    )
    db.add(room)
    db.commit()

    page_after = load_conversation_messages(db, conv.id, can_edit=True)
    v_after = page_after["views"][int(m_linked.id)]
    assert v_after["version"] != version_before
    assert v_after["invitation"]["status"] == "joined"
    assert v_after["invitation"]["chatroom_url"] == f"/channels/{channel.id}/chatrooms/{room.id}"


def test_chatrooms_section_nav_and_zero_db_query_outside_chatrooms(provider_page_context) -> None:  # noqa: F811
    from app.web.tenant_navigation import build_tenant_navigation

    # 1) 单参数向后兼容与条件插入顺序
    nav_default = build_tenant_navigation("/chatrooms")
    assert [item["label"] for item in nav_default["section_nav_items"]] == ["群列表", "跨群聊天", "群插件批量管理"]

    nav_with_inv = build_tenant_navigation("/chatrooms", show_group_invitations=True, pending_group_invitations=3)
    labels = [item["label"] for item in nav_with_inv["section_nav_items"]]
    assert labels == ["群列表", "入群邀请", "跨群聊天", "群插件批量管理"]
    assert nav_with_inv["section_nav_items"][1]["badge"] == 3
    assert nav_with_inv["section_nav_items"][1]["active"] is False

    nav_on_inv = build_tenant_navigation("/chatrooms/invitations", show_group_invitations=False, pending_group_invitations=0)
    assert nav_on_inv["section_nav_items"][1]["label"] == "入群邀请"
    assert nav_on_inv["section_nav_items"][1]["active"] is True
    assert nav_on_inv["section_nav_items"][1]["badge"] == 0

    # 2) 非 /chatrooms 路径零额外查库
    client, ids = provider_page_context
    _login(client, "admin")
    with (
        patch.object(group_invitations, "has_webridge_channels") as mock_has,
        patch.object(group_invitations, "pending_invitation_count") as mock_cnt,
    ):
        r_dash = client.get("/dashboard")
        assert r_dash.status_code == 200
        assert mock_has.call_count == 0
        assert mock_cnt.call_count == 0

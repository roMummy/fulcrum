"""微桥 8080 好友申请截留、加密暂存（点完即焚）与同意好友状态机。

设计红线：
- 零 DB 迁移：直接复用现有加密暂存表 `ipad_friend_requests`（按 channel_id 与 iPad 隔离）。
- 强凭据隔离：入站截留绝不进入 `raw_webhook_events`/`messages`/日志；
  `encrypt_username` 与 `ticket` 用 `encrypt_scoped_json` 加密存 `credentials`，
  认领即清空 `row.credentials = None`；`TaskJob` 在领取、结算、超时均擦除明文凭据。
- 协议防坑：命令参数 `{"encrypt_username", "ticket", "scene", [可选微信业务 "request_id"]}`，
  与命令信封 `request_id` 严格分离；`max_attempts=1`，超时置 `unknown` 绝不重试。
"""

from __future__ import annotations

import hashlib
import html
import json
import re
from typing import Any
from xml.etree import ElementTree

from sqlalchemy import func, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.time import now_shanghai
from app.models.entities import Bot, Channel, IpadFriendRequest as RequestRow, TaskJob
from app.services.plugin_secrets import PluginSecretError, decrypt_scoped_json, encrypt_scoped_json
from app.services.task_queue import complete_job, fail_job_terminal, parse_job_payload

from . import service, wakeup
from .contract import as_object, text
from .group_invitations import channel_capabilities, channel_is_online, channel_owner_account_id

logger = get_logger(__name__)

RELATED_TYPE = "webridge_friend_request"
CMD_ACCEPT_FRIEND = "accept_friend_request"

_SENSITIVE_KEYS = frozenset({"encrypt_username", "encryptusername", "ticket", "v1", "v2", "raw_xml", "rawxml", "xml"})
_NETWORK_OR_UNKNOWN_HINTS = ("timeout", "timed out", "network", "connection", "disconnect", "reset", "unknown")
_MSG_XML_RE = re.compile(r"<msg\b", re.IGNORECASE)


class FriendRequestActionError(ValueError):
    """微桥好友申请操作的业务与权限拒绝异常，携带 HTTP 状态码与中文提示。"""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _body(payload: dict[str, Any]) -> dict[str, Any]:
    raw_body = payload.get("body")
    return raw_body if isinstance(raw_body, dict) else payload


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if s.isascii() and s.isdigit():
        return int(s)
    return None


def _looks_like_friend_request_xml(raw: Any) -> bool:
    if not isinstance(raw, str) or len(raw) > 65536:
        return False
    if not _MSG_XML_RE.search(raw):
        return False
    lower = raw.lower()
    return "encryptusername=" in lower and "ticket=" in lower


def is_friend_request_event(payload: dict[str, Any]) -> bool:
    """识别微桥 8080 好友申请事件，含退回普通 message 的 raw_message_type=37 及 XML 兜底。"""

    if not isinstance(payload, dict):
        return False
    body = _body(payload)
    event_name = text(payload.get("event_name") or payload.get("event_type") or body.get("event_name")).lower()
    msg_type = text(body.get("msg_type") or body.get("message_type")).lower()
    if event_name in {"friend_request", "friend.request", "friend_request.received"} or msg_type == "friend_request":
        return True
    if _int_or_none(body.get("raw_message_type")) == 37 or _int_or_none(body.get("messageType")) == 37:
        return True
    for key in ("source_xml", "content_xml", "content"):
        if _looks_like_friend_request_xml(body.get(key)):
            return True
    return False


def _parse_safe_xml(raw: Any) -> dict[str, str]:
    if not isinstance(raw, str):
        return {}
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 65536:
        return {}
    if "&lt;msg" in cleaned[:256]:
        # 咕嘎助手个别版本会把微信 XML 再转义一层。
        cleaned = html.unescape(cleaned).strip()
    upper = cleaned.upper()
    if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
        return {}
    if not cleaned.startswith("<msg") or cleaned.startswith("<msg>"):
        # 群/私聊 XML 可能带 "wxid:\n" 前缀，也可能是 <msg><appmsg> 包装；只截微信好友申请根节点。
        match = re.search(r"<msg\b[^>]*(?:/>|>[\s\S]*?</msg>)", cleaned, re.IGNORECASE)
        if match:
            candidate = match.group(0)
            if "ENCRYPTUSERNAME=" in candidate.upper() or "TICKET=" in candidate.upper():
                cleaned = candidate
    try:
        root = ElementTree.fromstring(cleaned)
    except (ElementTree.ParseError, ValueError):
        return {}
    if root.tag != "msg":
        return {}
    return {
        "applicant": str(root.get("fromusername") or "").strip(),
        "nickname": str(root.get("fromnickname") or "").strip(),
        "encrypt_username": str(root.get("encryptusername") or "").strip(),
        "ticket": str(root.get("ticket") or "").strip(),
        "scene": str(root.get("scene") or "").strip(),
    }


def _scope(row: RequestRow) -> bytes:
    return json.dumps(
        [
            "fulcrum:webridge-friend-request:v1",
            row.tenant_id,
            row.channel_id,
            row.owner_wxid,
            row.applicant,
            row.ticket_digest,
        ],
        separators=(",", ":"),
    ).encode("utf-8")


def receive(db: Session, channel: Channel, payload: dict[str, Any]) -> RequestRow | None:
    """解析并加密暂存微桥 8080 好友申请；严禁将敏感凭据写入日志或普通消息表。"""

    if not is_friend_request_event(payload):
        return None
    owner = channel_owner_account_id(channel)
    if not owner or len(owner) > 128:
        return None

    body = _body(payload)
    xml_fields: dict[str, str] = {}
    for key in ("source_xml", "content_xml", "content"):
        parsed = _parse_safe_xml(body.get(key))
        if parsed:
            xml_fields = parsed
            break

    encrypt_username = str(body.get("encrypt_username") or body.get("encryptUsername") or xml_fields.get("encrypt_username") or "").strip()
    ticket = str(body.get("ticket") or xml_fields.get("ticket") or "").strip()
    source_request_id = str(body.get("request_id") or body.get("requestId") or "").strip()[:128]
    applicant = str(
        body.get("fromUser")
        or body.get("from_user")
        or body.get("sender_id")
        or xml_fields.get("applicant")
        or body.get("chat_id")
        or ""
    ).strip()[:128]
    nickname = str(
        body.get("fromNickName")
        or body.get("nick_name")
        or body.get("nickName")
        or body.get("nickname")
        or body.get("memberDisplayName")
        or body.get("memberNickName")
        or body.get("sender_name")
        or xml_fields.get("nickname")
        or ""
    ).strip()[:255]

    if not applicant:
        applicant = f"req_{source_request_id}"[:128] if source_request_id else "unknown_applicant"
    if applicant == owner or applicant.endswith("@chatroom"):
        return None

    raw_scene = body.get("scene") if body.get("scene") is not None else xml_fields.get("scene")
    if raw_scene is None and body.get("sceneId") is not None:
        raw_scene = body.get("sceneId")
    scene_int = _int_or_none(raw_scene)
    if scene_int is None or not (0 <= scene_int <= 255):
        scene_int = 0

    if ticket:
        ticket_digest = hashlib.sha256(ticket.encode("utf-8")).hexdigest()
    else:
        fallback_seed = source_request_id or str(body.get("message_id") or payload.get("event_id") or applicant)
        ticket_digest = hashlib.sha256(f"missing:{fallback_seed}".encode("utf-8")).hexdigest()

    key = {
        "tenant_id": channel.tenant_id,
        "channel_id": channel.id,
        "owner_wxid": owner,
        "ticket_digest": ticket_digest,
    }
    query = select(RequestRow).filter_by(**key)
    row = db.scalar(query.with_for_update())
    if row is not None and row.status != "unavailable":
        if not row.nickname and nickname:
            row.nickname = nickname
        return row

    fresh = row is None
    if fresh:
        row = RequestRow(
            **key,
            applicant=applicant,
            nickname=nickname,
            status="unavailable",
            credentials=None,
            received_at=now_shanghai(),
        )
    else:
        row.applicant = applicant
        if nickname:
            row.nickname = nickname

    has_valid_creds = (
        bool(encrypt_username)
        and bool(ticket)
        and len(encrypt_username) <= 8192
        and len(ticket) <= 8192
    )
    if has_valid_creds:
        secret_payload: dict[str, Any] = {
            "encrypt_username": encrypt_username,
            "ticket": ticket,
            "scene": scene_int,
        }
        if source_request_id:
            secret_payload["request_id"] = source_request_id
        try:
            row.credentials = encrypt_scoped_json(secret_payload, _scope(row))
            row.status = "pending"
        except PluginSecretError:
            row.credentials = None
            row.status = "unavailable"
    else:
        row.credentials = None
        row.status = "unavailable"

    if fresh:
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            return db.scalar(query.with_for_update())
    else:
        db.flush()

    logger.info(
        "webridge friend request captured",
        extra={
            "channel_id": int(channel.id),
            "request_row_id": int(row.id),
            "status": row.status,
            "scene": scene_int,
        },
    )
    return row


def active_channels(tenant_id: int):
    """查询当前租户下未删除、支持好友申请收件箱的渠道（微桥 / 咕嘎助手）。"""

    return (
        select(Channel)
        .join(Bot, Bot.id == Channel.bot_id)
        .where(
            Channel.tenant_id == tenant_id,
            Bot.tenant_id == tenant_id,
            Channel.channel_type.in_(("wechat_webridge", "wechat_gugatool")),
            Channel.deleted_at.is_(None),
            Bot.deleted_at.is_(None),
        )
    )


def pending_count(db: Session, tenant_id: int, *, channel_id: int | None = None) -> int:
    """统计当前租户（或指定微桥渠道）下当前登录账号待处理的好友申请数量。"""

    channels = list(db.scalars(active_channels(tenant_id).order_by(Channel.id.asc())).all())
    if channel_id is not None:
        channels = [ch for ch in channels if int(ch.id) == int(channel_id)]
    owner_pairs = [
        (int(ch.id), owner)
        for ch in channels
        if (owner := channel_owner_account_id(ch))
    ]
    if not owner_pairs:
        return 0
    total = db.scalar(
        select(func.count(RequestRow.id)).where(
            RequestRow.tenant_id == tenant_id,
            tuple_(RequestRow.channel_id, RequestRow.owner_wxid).in_(owner_pairs),
            RequestRow.status == "pending",
        )
    )
    return int(total or 0)


def disabled_reason(
    status: str,
    *,
    can_edit: bool,
    enabled: bool,
    online: bool,
    supports_accept: bool,
    channel_type: str = "wechat_webridge",
) -> str:
    """计算好友申请不可点击同意时的简短中文原因（微桥 / 咕嘎助手）。"""

    if status == "unavailable":
        return "申请凭据不完整，无法远程同意"
    if status != "pending":
        return ""
    if not can_edit:
        return "当前为只读权限，无操作权限"
    label = "咕嘎助手" if channel_type == "wechat_gugatool" else "微桥"
    if not enabled:
        return f"{label}账号已停用"
    if not online:
        if channel_type == "wechat_gugatool":
            return f"{label}当前离线，请恢复连接后再试"
        return "微桥设备当前离线，请恢复连接后再试"
    if not supports_accept:
        return f"{label}版本暂不支持同意好友申请，请升级重连"
    return ""


def accept(
    db: Session,
    tenant_id: int,
    channel_id: int,
    request_id: int,
) -> tuple[Channel, RequestRow, TaskJob]:
    """行锁认领待处理好友申请，解密后立刻销毁密文并入队单次 `accept_friend_request`。

    调用方负责 `db.commit()` 并在提交后 `wakeup.notify(int(channel.id))`。
    """

    channel = db.scalar(
        active_channels(tenant_id)
        .where(Channel.id == channel_id)
        .with_for_update()
    )
    if channel is None:
        raise FriendRequestActionError(404, "未找到对应的账号渠道")
    label = "咕嘎助手" if channel.channel_type == "wechat_gugatool" else "微桥"
    if not channel.is_enabled or channel.bot is None or not channel.bot.is_enabled:
        raise FriendRequestActionError(400, f"当前{label}账号已停用，无法执行操作")

    owner = channel_owner_account_id(channel)
    if not owner:
        raise FriendRequestActionError(400, f"{label}设备尚未完成账号注册，请稍后重试")

    row = db.scalar(
        select(RequestRow)
        .where(
            RequestRow.id == request_id,
            RequestRow.tenant_id == tenant_id,
            RequestRow.channel_id == channel.id,
            RequestRow.owner_wxid == owner,
        )
        .with_for_update()
    )
    if row is None:
        raise FriendRequestActionError(404, "当前账号下未找到该好友申请")

    if not channel_is_online(channel):
        if channel.channel_type == "wechat_gugatool":
            raise FriendRequestActionError(400, "咕嘎助手当前离线，请恢复连接后再操作")
        raise FriendRequestActionError(400, "微桥设备当前离线，请恢复连接后再操作")
    if CMD_ACCEPT_FRIEND not in channel_capabilities(channel):
        if channel.channel_type == "wechat_gugatool":
            raise FriendRequestActionError(400, "手机端未声明同意好友申请能力，请更新并重新连接咕嘎助手")
        raise FriendRequestActionError(400, "设备未声明同意好友申请能力，请更新并重新连接微桥")
    if row.status == "unavailable":
        raise FriendRequestActionError(409, "该好友申请凭据不可用，无法远程同意")
    if row.status != "pending":
        raise FriendRequestActionError(409, "该好友申请已处理或正在处理中，请勿重复提交")

    try:
        creds = decrypt_scoped_json(row.credentials or "", _scope(row))
    except PluginSecretError as exc:
        row.credentials = None
        row.status = "unavailable"
        db.flush()
        raise FriendRequestActionError(409, "无法读取申请凭据，未提交") from exc

    encrypt_username = str(creds.get("encrypt_username") or "").strip()
    ticket = str(creds.get("ticket") or "").strip()
    scene = _int_or_none(creds.get("scene"))
    if not encrypt_username or not ticket:
        row.credentials = None
        row.status = "unavailable"
        db.flush()
        raise FriendRequestActionError(409, "申请凭据不完整，未提交")

    # 点完即焚：解密成功立刻销毁暂存密文并置 submitted，防止任何并发二次提交。
    row.credentials = None
    row.status = "submitted"
    row.claimed_at = now_shanghai()

    params: dict[str, Any] = {
        "encrypt_username": encrypt_username,
        "ticket": ticket,
        "scene": scene if scene is not None and 0 <= scene <= 255 else 0,
    }
    source_req_id = str(creds.get("request_id") or "").strip()
    if source_req_id:
        # 微信业务申请 ID 仅在存在时透传，与命令信封 request_id 严格分离。
        params["request_id"] = source_req_id

    if channel.channel_type == "wechat_gugatool":
        from app.services.guga_agent import service as guga_service

        job = guga_service.enqueue_command(
            db, channel, command_name=CMD_ACCEPT_FRIEND, params=params,
            priority=105, purpose="friend_request",
        )
    else:
        job = service.enqueue_command(
            db,
            channel,
            command_name=CMD_ACCEPT_FRIEND,
            args=params,
            priority=105,
        )
    job.max_attempts = 1
    job.related_type = RELATED_TYPE
    job.related_id = int(row.id)
    db.flush()
    return channel, row, job


def scrub_job_credentials(job: TaskJob) -> None:
    """擦除 TaskJob.payload_json 中的 encrypt_username 与 ticket，保留命令类型与信封 request_id。"""

    data = parse_job_payload(job)
    command = as_object(data.get("command"))
    if not command:
        return
    changed = False
    for container_key in ("params", "args"):
        container = command.get(container_key)
        if isinstance(container, dict):
            for key in list(container.keys()):
                if str(key).lower() in _SENSITIVE_KEYS:
                    container.pop(key, None)
                    changed = True
    if changed:
        job.payload_json = json.dumps(data, ensure_ascii=False, sort_keys=True)


def _sanitize_result(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _sanitize_result(val)
            for key, val in value.items()
            if str(key).lower() not in _SENSITIVE_KEYS
        }
    if isinstance(value, list):
        return [_sanitize_result(item) for item in value]
    return value


def _is_explicit_rejection(error_code: str, error_message: str) -> bool:
    if not error_code and not error_message:
        return False
    combined = f"{error_code} {error_message}".lower()
    return not any(hint in combined for hint in _NETWORK_OR_UNKNOWN_HINTS)


def handle_command_result(
    db: Session,
    channel: Channel,
    job: TaskJob,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """处理 `accept_friend_request` 手机回报，双保险擦除凭据并自动同步好友列表。"""

    scrub_job_credentials(job)
    if job.status in {"completed", "failed"}:
        db.commit()
        return {"ok": True, "deduplicated": True, "job_id": int(job.id), "status": job.status}

    result = as_object(payload.get("result"))
    inner = as_object(result.get("result")) or result
    outer_ok = bool(payload["ok"]) if "ok" in payload else bool(result.get("ok"))
    inner_ok = outer_ok if "ok" not in inner else bool(inner.get("ok"))
    error_code = text(inner.get("error_code") or result.get("error_code") or payload.get("error_code"))[:64]
    error_message = text(
        inner.get("error")
        or inner.get("error_message")
        or inner.get("message")
        or result.get("error")
        or payload.get("error")
    )[:512]

    row = (
        db.scalar(
            select(RequestRow)
            .where(
                RequestRow.id == int(job.related_id),
                RequestRow.tenant_id == channel.tenant_id,
                RequestRow.channel_id == channel.id,
            )
            .with_for_update()
        )
        if job.related_id
        else None
    )
    if row is not None:
        row.credentials = None

    sanitized_payload = _sanitize_result(payload)
    if outer_ok and inner_ok:
        if row is not None:
            row.status = "confirmed"
        if channel.channel_type == "wechat_gugatool":
            from app.services.guga_agent import service as guga_service

            guga_service.enqueue_command(db, channel, command_name="get_friend_list", params={}, priority=20, purpose="friend_sync")
        else:
            service.enqueue_command(db, channel, command_name="friends_all", args={}, priority=20)
        complete_job(db, job, result={"webridge": sanitized_payload})
        wakeup.notify(int(channel.id), 1.0)
        logger.info(
            "webridge friend request accepted",
            extra={"channel_id": int(channel.id), "job_id": int(job.id), "request_row_id": int(row.id) if row else None},
        )
        return {"ok": True, "job_id": int(job.id), "status": "completed"}

    if row is not None:
        row.status = "rejected" if _is_explicit_rejection(error_code, error_message) else "unknown"
    fail_reason = error_message or error_code or "webridge_friend_request_failed"
    fail_job_terminal(db, job, error_message=fail_reason, result={"webridge": sanitized_payload})
    logger.warning(
        "webridge friend request failed",
        extra={
            "channel_id": int(channel.id),
            "job_id": int(job.id),
            "request_row_id": int(row.id) if row else None,
            "final_status": row.status if row else "",
            "error_code": error_code,
        },
    )
    return {"ok": True, "job_id": int(job.id), "status": "failed"}


def handle_command_timeout(db: Session, channel: Channel, job: TaskJob) -> None:
    """超时回收：双保险擦除任务凭据并将 submitted 置为 unknown，绝不重试。"""

    scrub_job_credentials(job)
    if not job.related_id:
        return
    row = db.scalar(
        select(RequestRow)
        .where(
            RequestRow.id == int(job.related_id),
            RequestRow.tenant_id == channel.tenant_id,
            RequestRow.channel_id == channel.id,
        )
        .with_for_update()
    )
    if row is None:
        return
    row.credentials = None
    if row.status == "submitted":
        row.status = "unknown"

"""微桥 8080 私聊入群邀请识别、收件箱视图、同意加群状态机与结果回写。

协议硬约束：
- `get_group_invitation` / `accept_group_invitation` 入参仅允许 `{"message_id": "<uint64 正整数字符串>"}`。
- 严禁存储、返回或打印含 `ticket` 的原始邀请 URL。
- `accept_group_invitation` 严禁自动重试（`max_attempts=1`）；超时置 `unknown`，禁止重复同意。
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import func, select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.time import ensure_shanghai_datetime, now_shanghai
from app.models.entities import (
    Bot,
    Channel,
    Chatroom,
    Conversation,
    TaskJob,
    WebridgeGroupInvitation,
    WorkWechatContact,
)
from app.services.account_presence import build_account_presence
from app.services.directory_pages import PAGE_SIZE, _page
from app.services.task_queue import complete_job, fail_job_terminal, parse_job_payload

from . import group_sync, service, wakeup
from .contract import as_object, text

logger = get_logger(__name__)

RELATED_TYPE = "webridge_group_invitation"
INBOX_CHANNEL_TYPES = ("wechat_webridge", "wechat_gugatool")
CMD_GET_INVITATION = "get_group_invitation"
CMD_ACCEPT_INVITATION = "accept_group_invitation"

INVITE_URL_HOST = "support.weixin.qq.com"
INVITE_URL_PATH = "/cgi-bin/mmsupport-bin/addchatroombyinvite"
UINT64_MAX = (1 << 64) - 1

_UINT64_RE = re.compile(r"^[1-9][0-9]{0,19}$")
# 咕嘎助手事件 ID 是 UUID（或本地/服务端数字 ID），入参/出参只允许安全字符。
_GUGATOOL_MESSAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_CDATA_RE = re.compile(r"^\s*<!\[CDATA\[(.*?)\]\]>\s*$", re.DOTALL)
_XML_TAG_CACHE: dict[str, re.Pattern[str]] = {}

TERMINAL_FAILED_CODES = frozenset({
    "MESSAGE_CONTEXT_NOT_FOUND",
    "INVITATION_EXPIRED",
    "INVITATION_USED",
    "INVITATION_INVALID",
    "UNSUPPORTED_INVITATION_FLOW",
})

PENDING_BADGE_STATUSES = ("pending", "ready")
STATUS_FILTER_GROUPS: dict[str, tuple[str, ...]] = {
    "pending": ("pending", "ready", "querying", "accepting"),
    "done": ("joined", "already_joined"),
    "attention": ("accepted", "restricted", "failed", "unknown"),
}

STATUS_META: dict[str, tuple[str, str]] = {
    "pending": ("待处理", "pending"),
    "querying": ("查询中", "working"),
    "ready": ("可加入", "pending"),
    "accepting": ("提交中", "working"),
    "accepted": ("已接受，待核实", "warning"),
    "joined": ("已入群", "success"),
    "already_joined": ("已在群中", "success"),
    "restricted": ("受限不可加", "warning"),
    "failed": ("失败/已过期", "error"),
    "unknown": ("结果待核实", "warning"),
}

_SENSITIVE_RESULT_KEYS = frozenset({"url", "invite_url", "app_msg_url", "ticket", "raw_url", "raw_xml", "xml", "rawxml"})


class InvitationActionError(ValueError):
    """入群邀请操作的业务与权限拒绝异常，携带 HTTP 状态码与中文提示。"""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def strip_cdata(value: Any) -> str:
    """剥离字符串外层的 `<![CDATA[...]]>` 与首尾空白。"""

    if value is None:
        return ""
    cleaned = str(value).strip()
    while True:
        match = _CDATA_RE.match(cleaned)
        if not match:
            break
        cleaned = match.group(1).strip()
    return cleaned


def _xml_tag_text(xml_text: str, tag: str) -> str:
    if not xml_text:
        return ""
    pattern = _XML_TAG_CACHE.get(tag)
    if pattern is None:
        pattern = re.compile(rf"<{tag}\b[^>]*>(.*?)</{tag}>", re.IGNORECASE | re.DOTALL)
        _XML_TAG_CACHE[tag] = pattern
    match = pattern.search(xml_text)
    return strip_cdata(match.group(1)) if match else ""


def is_valid_message_id(value: Any) -> bool:
    """校验微桥 8080 要求的 uint64 正整数十进制字符串（无前导零，<= 2^64-1）。"""

    if not isinstance(value, str):
        return False
    if not _UINT64_RE.match(value):
        return False
    return int(value) <= UINT64_MAX


def is_valid_invitation_message_id(value: Any, channel_type: str = "wechat_webridge") -> bool:
    """按渠道校验邀请消息 ID：微桥仍要求 uint64；咕嘎助手允许 UUID / 数字等安全 ID。"""

    if channel_type == "wechat_gugatool":
        return isinstance(value, str) and bool(_GUGATOOL_MESSAGE_ID_RE.match(value))
    return is_valid_message_id(value)


def is_group_invitation_url(url: str) -> bool:
    """精确校验微信入群邀请链接：https://support.weixin.qq.com/cgi-bin/mmsupport-bin/addchatroombyinvite。"""

    cleaned = strip_cdata(url)
    if not cleaned:
        return False
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return False
    return (
        parsed.scheme.lower() == "https"
        and (parsed.hostname or "").lower() == INVITE_URL_HOST
        and parsed.port is None
        and parsed.path == INVITE_URL_PATH
    )


def channel_label(channel_or_type: Any) -> str:
    """收件箱面向用户的渠道称呼；未知渠道沿用微桥旧文案保持兼容。"""

    ctype = channel_or_type if isinstance(channel_or_type, str) else str(getattr(channel_or_type, "channel_type", "") or "")
    return "咕嘎助手" if ctype == "wechat_gugatool" else "微桥"


def inbox_url_prefix(channel_or_type: Any) -> str:
    ctype = channel_or_type if isinstance(channel_or_type, str) else str(getattr(channel_or_type, "channel_type", "") or "")
    return "wechat-gugatool" if ctype == "wechat_gugatool" else "wechat-webridge"


def _runtime_snapshot(channel: Channel) -> dict[str, Any]:
    try:
        runtime = json.loads(channel.runtime_info_json or "{}")
    except (TypeError, ValueError):
        runtime = {}
    return runtime if isinstance(runtime, dict) else {}


def channel_owner_account_id(channel: Channel) -> str:
    """读取渠道当前已注册登录的微信账号 ID（微桥 / 咕嘎助手 Agent）。"""

    if channel.channel_type == "wechat_gugatool":
        runtime = _runtime_snapshot(channel)
        guga = runtime.get("guga_agent") if isinstance(runtime.get("guga_agent"), dict) else {}
        profile = runtime.get("account_profile") if isinstance(runtime.get("account_profile"), dict) else {}
        connection = runtime.get("account_connection") if isinstance(runtime.get("account_connection"), dict) else {}
        return text(guga.get("account_id") or profile.get("account_id") or connection.get("account_id"))[:128]
    bridge = service._runtime(channel).get("webridge")
    if not isinstance(bridge, dict):
        return ""
    return text(bridge.get("account_id"))[:128]


def channel_capabilities(channel: Channel) -> set[str]:
    """读取渠道最近一次注册/上报的能力集合（微桥 capabilities / 咕嘎助手 Agent capabilities）。"""

    if channel.channel_type == "wechat_gugatool":
        runtime = _runtime_snapshot(channel)
        agent = runtime.get("guga_agent") if isinstance(runtime.get("guga_agent"), dict) else {}
        raw = agent.get("capabilities")
        if not isinstance(raw, list):
            return set()
        return {text(item) for item in raw if text(item)}
    bridge = service._runtime(channel).get("webridge")
    if not isinstance(bridge, dict):
        return set()
    raw = bridge.get("capabilities")
    if not isinstance(raw, list):
        return set()
    return {text(item) for item in raw if text(item)}


def channel_is_online(channel: Channel) -> bool:
    """复用账号在线状态判定。"""

    return build_account_presence(channel)["state"] == "online"


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    return None


def _resolve_received_at(normalized: dict[str, Any]) -> datetime:
    details = as_object(normalized.get("details"))
    raw_ts = details.get("create_time", details.get("timestamp"))
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and raw_ts > 0:
        ts = float(raw_ts)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return ensure_shanghai_datetime(datetime.fromtimestamp(ts))
        except (OSError, OverflowError, ValueError):
            pass
    return now_shanghai()


def observe_inbound_event(
    db: Session,
    channel: Channel,
    normalized: dict[str, Any],
    conversation: Conversation,
) -> WebridgeGroupInvitation | None:
    """入站事件识别：仅捕获当前登录账号收到的普通私聊入群邀请卡片。

    调用方负责提交事务；本函数绝不落库或打日志原始含 ticket 的 URL。
    """

    if channel.channel_type not in INBOX_CHANNEL_TYPES:
        return None
    if str(conversation.chat_type or "") != "direct":
        return None
    if str(conversation.external_id or "").endswith("@chatroom"):
        return None
    details = as_object(normalized.get("details"))
    if details.get("from_self") is True:
        return None
    owner_account_id = channel_owner_account_id(channel)
    if not owner_account_id:
        return None

    message = as_object(normalized.get("message"))
    sender_id = text(message.get("sender_id") or conversation.external_id)[:128]
    if sender_id and sender_id == owner_account_id:
        return None

    raw_msg_type = _int_or_none(details.get("raw_message_type"))
    app_msg_type = _int_or_none(details.get("app_msg_type"))
    msg_type = text(message.get("message_type")).lower()
    msg_subtype = text(details.get("msg_subtype")).lower()
    xml_source = str(details.get("content_xml") or message.get("content") or "")
    appmsg = as_object(details.get("appmsg"))
    if app_msg_type is None and raw_msg_type == 49:
        app_msg_type = _int_or_none(appmsg.get("type")) or _int_or_none(_xml_tag_text(xml_source, "type"))

    is_link_card = (raw_msg_type == 49 and app_msg_type == 5) or (
        msg_type == "link" and msg_subtype == "link"
    )
    if not is_link_card and channel.channel_type == "wechat_gugatool" and raw_msg_type == 49:
        # 咕嘎助手把 appmsg 49/5 归一为 message_type=link + details.appmsg.kind=link。
        is_link_card = msg_type == "link" or text(appmsg.get("kind")).lower() == "link"
    if not is_link_card:
        return None

    media = as_object(details.get("media"))
    invite_url = (
        strip_cdata(media.get("app_msg_url"))
        or _xml_tag_text(xml_source, "url")
        or strip_cdata(appmsg.get("url"))
    )
    if not is_group_invitation_url(invite_url):
        return None

    raw_message_id = message.get("external_message_id")
    message_id = str(raw_message_id).strip() if raw_message_id is not None else ""
    if not is_valid_invitation_message_id(message_id, channel.channel_type):
        return None

    card_title = (
        strip_cdata(details.get("app_msg_title")) or _xml_tag_text(xml_source, "title") or strip_cdata(appmsg.get("title"))
    )[:255]
    card_desc = (
        strip_cdata(details.get("app_msg_desc")) or _xml_tag_text(xml_source, "des") or strip_cdata(appmsg.get("description"))
    )[:512]
    inviter_name = text(message.get("sender_name"))[:255] or None
    if (not inviter_name or inviter_name == sender_id) and sender_id:
        contact = db.scalar(
            select(WorkWechatContact).where(
                WorkWechatContact.tenant_id == channel.tenant_id,
                WorkWechatContact.channel_id == channel.id,
                WorkWechatContact.contact_external_id == sender_id,
            ).limit(1)
        )
        if contact is not None:
            inviter_name = text(contact.display_name or contact.name)[:255] or inviter_name

    url_digest = hashlib.sha256(invite_url.encode("utf-8")).hexdigest()
    existing = db.scalar(
        select(WebridgeGroupInvitation).where(
            WebridgeGroupInvitation.tenant_id == channel.tenant_id,
            WebridgeGroupInvitation.channel_id == channel.id,
            WebridgeGroupInvitation.owner_account_id == owner_account_id,
            WebridgeGroupInvitation.message_id == message_id,
        ).limit(1)
    )
    if existing is not None:
        if not existing.inviter_name and inviter_name:
            existing.inviter_name = inviter_name
        return existing

    row = WebridgeGroupInvitation(
        tenant_id=channel.tenant_id,
        channel_id=channel.id,
        owner_account_id=owner_account_id,
        message_id=message_id,
        url_digest=url_digest,
        inviter_external_id=sender_id,
        inviter_name=inviter_name,
        card_title=card_title,
        card_desc=card_desc,
        status="pending",
        request_submitted=False,
        membership_verified=False,
        received_at=_resolve_received_at(normalized),
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        return db.scalar(
            select(WebridgeGroupInvitation).where(
                WebridgeGroupInvitation.tenant_id == channel.tenant_id,
                WebridgeGroupInvitation.channel_id == channel.id,
                WebridgeGroupInvitation.owner_account_id == owner_account_id,
                WebridgeGroupInvitation.message_id == message_id,
            ).limit(1)
        )
    logger.info(
        "webridge group invitation captured",
        extra={
            "channel_id": int(channel.id),
            "invitation_id": int(row.id),
            "message_id": message_id,
            "inviter_external_id": sender_id,
        },
    )
    return row


def can_query_row(
    row: WebridgeGroupInvitation,
    *,
    can_edit: bool,
    channel_usable: bool,
    supports_query: bool,
) -> bool:
    """按契约第 3 节计算是否允许执行「查询详情/刷新状态」。"""

    if not (can_edit and channel_usable and supports_query):
        return False
    if row.status in ("querying", "accepting", "joined", "already_joined"):
        return False
    if row.status == "failed":
        if row.request_submitted:
            return True
        return (row.error_code or "") not in TERMINAL_FAILED_CODES
    return row.status in ("pending", "ready", "accepted", "unknown", "restricted")


def can_accept_row(
    row: WebridgeGroupInvitation,
    *,
    can_edit: bool,
    channel_usable: bool,
    supports_accept: bool,
) -> bool:
    """按契约第 3 节计算是否允许执行「同意加入」。"""

    if not (can_edit and channel_usable and supports_accept):
        return False
    if row.request_submitted:
        return False
    if row.status in ("pending", "ready"):
        return True
    if row.status == "failed":
        return (row.error_code or "") not in TERMINAL_FAILED_CODES
    return False


def invitation_disabled_reason(
    row: WebridgeGroupInvitation,
    *,
    can_edit: bool,
    enabled: bool,
    has_owner: bool,
    online: bool,
    supports_accept: bool,
    can_accept: bool,
    channel_type: str = "wechat_webridge",
) -> str:
    """统一计算不可点击「同意加入」的中文原因，供收件箱与消息中心共同消费。"""

    if row.status in ("querying", "accepting", "joined", "already_joined") or can_accept:
        return ""
    label = channel_label(channel_type)
    if not can_edit:
        return "当前为只读权限，无操作权限"
    if not enabled:
        return f"{label}账号已停用"
    if not has_owner or not online:
        if channel_type == "wechat_gugatool":
            return f"{label}当前离线，请恢复连接后再试"
        return "微桥设备当前离线，请恢复连接后再试"
    if not supports_accept:
        if channel_type == "wechat_gugatool":
            return f"{label}版本暂不支持远程同意，请升级重连"
        return "微桥版本暂不支持远程同意，请升级重连"
    if row.status in ("accepted", "unknown") or row.request_submitted:
        return "已发起同意，请点击刷新状态核实"
    if row.status == "restricted":
        return row.error_message or (
            f"受限：{row.restriction_code}" if row.restriction_code else "当前邀请受限，暂不可加入"
        )
    if row.status == "failed":
        if row.error_message:
            return row.error_message
        if row.error_code == "MESSAGE_CONTEXT_NOT_FOUND":
            return "原消息已超出手机缓存窗口"
        return "当前邀请不可加入"
    return ""


def build_untracked_invitation_card(view: dict[str, Any], channel: Channel | None) -> dict[str, Any]:
    """未命中已入库记录但属于微信入群邀请链接时，生成统一脱敏降级卡片数据。"""

    cid = int(channel.id) if channel is not None and channel.id else 0
    return {
        "linked": False,
        "id": 0,
        "channel_id": cid,
        "room_name": "",
        "card_title": str(view.get("title") or "入群邀请"),
        "card_desc": str(view.get("desc") or ""),
        "member_count": None,
        "status": "untracked",
        "status_label": "未纳入列表",
        "status_tone": "pending",
        "error_code": "",
        "error_message": "",
        "restriction_code": "",
        "warning": "",
        "can_accept": False,
        "can_query": False,
        "disabled_reason": "入群邀请（未纳入当前账号可处理列表）",
        "chatroom_url": "",
        "inbox_url": f"/chatrooms/invitations?channel_id={cid}" if cid else "/chatrooms/invitations",
        "accept_url": "",
        "query_url": "",
        "updated_at": "",
    }


def lookup_for_messages(
    db: Session,
    channel: Channel | None,
    messages: list[Any],
    *,
    can_edit: bool = False,
) -> dict[int, dict[str, Any]]:
    """为消息中心的一页私聊消息批量关联入群邀请记录（微桥 / 咕嘎助手，单次 SQL，严禁 N+1）。"""

    if channel is None or channel.channel_type not in INBOX_CHANNEL_TYPES or not messages:
        return {}
    owner = channel_owner_account_id(channel)
    if not owner:
        return {}

    ext_to_msg_ids: dict[str, list[int]] = {}
    for msg in messages:
        ext_id = str(getattr(msg, "external_message_id", None) or "").strip()
        if is_valid_invitation_message_id(ext_id, channel.channel_type):
            ext_to_msg_ids.setdefault(ext_id, []).append(int(msg.id))
    if not ext_to_msg_ids:
        return {}

    def _query_records() -> list[WebridgeGroupInvitation]:
        return list(
            db.scalars(
                select(WebridgeGroupInvitation).where(
                    WebridgeGroupInvitation.tenant_id == channel.tenant_id,
                    WebridgeGroupInvitation.channel_id == channel.id,
                    WebridgeGroupInvitation.owner_account_id == owner,
                    WebridgeGroupInvitation.message_id.in_(list(ext_to_msg_ids.keys())),
                )
            ).all()
        )

    records = _query_records()
    if not records:
        return {}

    # 若当前页存在进行中邀请，顺带触发一次超时回收，避免离线场景卡片长期停在提交中/查询中。
    if any(rec.status in ("querying", "accepting") for rec in records):
        if channel.channel_type == "wechat_gugatool":
            from app.services.guga_agent import service as guga_service

            reaped = guga_service.reap_stale_commands(db, channel)
        else:
            reaped = service.reap_stale_commands(db, channel)
        if reaped > 0:
            db.commit()
            records = _query_records()

    room_lookup: dict[str, int] = {}
    room_ids = list({rec.room_id for rec in records if rec.room_id})
    if room_ids:
        for room_db_id, ext_id in db.execute(
            select(Chatroom.id, Chatroom.external_id).where(
                Chatroom.tenant_id == channel.tenant_id,
                Chatroom.channel_id == channel.id,
                Chatroom.external_id.in_(room_ids),
            )
        ).all():
            room_lookup[str(ext_id)] = int(room_db_id)

    bot = db.get(Bot, int(channel.bot_id)) if channel.bot_id else None
    enabled = bool(channel.is_enabled and bot is not None and bot.deleted_at is None and bot.is_enabled)
    online = channel_is_online(channel)
    usable = enabled and online and bool(owner)
    caps = channel_capabilities(channel)
    supports_accept = CMD_ACCEPT_INVITATION in caps
    supports_query = CMD_GET_INVITATION in caps
    cid = int(channel.id)
    url_prefix = inbox_url_prefix(channel.channel_type)

    result: dict[int, dict[str, Any]] = {}
    for rec in records:
        status_label, status_tone = STATUS_META.get(rec.status, (rec.status, "pending"))
        can_query = can_query_row(
            rec,
            can_edit=can_edit,
            channel_usable=usable,
            supports_query=supports_query,
        )
        can_accept = can_accept_row(
            rec,
            can_edit=can_edit,
            channel_usable=usable,
            supports_accept=supports_accept,
        )
        disabled_reason = invitation_disabled_reason(
            rec,
            can_edit=can_edit,
            enabled=enabled,
            has_owner=bool(owner),
            online=online,
            supports_accept=supports_accept,
            can_accept=can_accept,
            channel_type=channel.channel_type,
        )
        room_db_id = room_lookup.get(rec.room_id) if rec.room_id else None
        chatroom_url = f"/channels/{cid}/chatrooms/{room_db_id}" if room_db_id else ""
        card = {
            "linked": True,
            "id": int(rec.id),
            "channel_id": cid,
            "room_name": rec.room_name or "",
            "card_title": rec.card_title or "",
            "card_desc": rec.card_desc or "",
            "member_count": rec.member_count,
            "status": rec.status,
            "status_label": status_label,
            "status_tone": status_tone,
            "error_code": rec.error_code or "",
            "error_message": rec.error_message or "",
            "restriction_code": rec.restriction_code or "",
            "warning": rec.warning or "",
            "can_accept": can_accept,
            "can_query": can_query,
            "disabled_reason": disabled_reason,
            "chatroom_url": chatroom_url,
            "inbox_url": f"/chatrooms/invitations?channel_id={cid}",
            "accept_url": f"/channels/{cid}/{url_prefix}/invitations/{int(rec.id)}/accept",
            "query_url": f"/channels/{cid}/{url_prefix}/invitations/{int(rec.id)}/query",
            "updated_at": rec.updated_at.isoformat() if rec.updated_at else "",
        }
        for msg_id in ext_to_msg_ids.get(rec.message_id, ()):
            result[msg_id] = dict(card)
    return result


def active_webridge_channels(db: Session, tenant_id: int) -> list[Channel]:
    """查询当前租户下所有未删除、支持入群邀请收件箱的渠道（微桥 / 咕嘎助手）。"""

    return list(
        db.scalars(
            select(Channel)
            .join(Bot, Bot.id == Channel.bot_id)
            .where(
                Channel.tenant_id == tenant_id,
                Bot.tenant_id == tenant_id,
                Channel.channel_type.in_(INBOX_CHANNEL_TYPES),
                Channel.deleted_at.is_(None),
                Bot.deleted_at.is_(None),
            )
            .order_by(Channel.id.asc())
        ).all()
    )


def pending_invitation_count(db: Session, tenant_id: int, *, channel_id: int | None = None) -> int:
    """统计当前租户（或指定微桥渠道）下当前登录账号的待处理入群邀请数量。"""

    channels = active_webridge_channels(db, tenant_id)
    if channel_id is not None:
        channels = [ch for ch in channels if int(ch.id) == int(channel_id)]
    owner_pairs = [
        (int(ch.id), owner)
        for ch in channels
        if (owner := channel_owner_account_id(ch))
    ]
    if not owner_pairs:
        return 0
    count = db.scalar(
        select(func.count(WebridgeGroupInvitation.id)).where(
            WebridgeGroupInvitation.tenant_id == tenant_id,
            tuple_(WebridgeGroupInvitation.channel_id, WebridgeGroupInvitation.owner_account_id).in_(owner_pairs),
            WebridgeGroupInvitation.status.in_(PENDING_BADGE_STATUSES),
        )
    )
    return int(count or 0)


def has_webridge_channels(db: Session, tenant_id: int) -> bool:
    """当前租户是否存在未删除的微桥渠道。"""

    return bool(active_webridge_channels(db, tenant_id))


def build_invitations_page(
    db: Session,
    *,
    tenant_id: int,
    channel_id: int = 0,
    status: str = "",
    page: int = 1,
    can_edit: bool = False,
) -> dict[str, Any]:
    """构造 GET /chatrooms/invitations 所需的完整模板上下文数据。"""

    raw_channels = active_webridge_channels(db, tenant_id)
    channel_views: list[dict[str, Any]] = []
    channel_map: dict[int, dict[str, Any]] = {}
    owner_pairs: list[tuple[int, str]] = []

    for ch in raw_channels:
        owner = channel_owner_account_id(ch)
        caps = channel_capabilities(ch)
        online = channel_is_online(ch)
        enabled = bool(ch.is_enabled and ch.bot is not None and ch.bot.is_enabled)
        item = {
            "id": int(ch.id),
            "name": ch.name or f"{channel_label(ch.channel_type)} #{ch.id}",
            "channel_type": str(ch.channel_type or ""),
            "online": online,
            "enabled": enabled,
            "usable": enabled and online and bool(owner),
            "supports_accept": CMD_ACCEPT_INVITATION in caps,
            "supports_query": CMD_GET_INVITATION in caps,
            "owner_account_id": owner,
        }
        channel_views.append(item)
        channel_map[int(ch.id)] = item
        if owner and (not channel_id or int(ch.id) == int(channel_id)):
            owner_pairs.append((int(ch.id), owner))

    normalized_status = status if status in STATUS_FILTER_GROUPS else ""
    counts = {"total": 0, "pending": 0, "done": 0, "attention": 0}
    if not owner_pairs:
        return {
            "rows": [],
            "channels": [
                {
                    "id": item["id"],
                    "name": item["name"],
                    "online": item["online"],
                    "supports_accept": item["supports_accept"],
                    "supports_query": item["supports_query"],
                }
                for item in channel_views
            ],
            "channel_id": int(channel_id or 0),
            "status": normalized_status,
            "counts": counts,
            "paging": _page(0, page),
        }

    base_filter = (
        WebridgeGroupInvitation.tenant_id == tenant_id,
        tuple_(WebridgeGroupInvitation.channel_id, WebridgeGroupInvitation.owner_account_id).in_(owner_pairs),
    )

    status_counts = db.execute(
        select(WebridgeGroupInvitation.status, func.count(WebridgeGroupInvitation.id))
        .where(*base_filter)
        .group_by(WebridgeGroupInvitation.status)
    ).all()
    for st, cnt in status_counts:
        c = int(cnt or 0)
        counts["total"] += c
        if st in STATUS_FILTER_GROUPS["pending"]:
            counts["pending"] += c
        elif st in STATUS_FILTER_GROUPS["done"]:
            counts["done"] += c
        elif st in STATUS_FILTER_GROUPS["attention"]:
            counts["attention"] += c

    stmt = select(WebridgeGroupInvitation).where(*base_filter)
    if normalized_status:
        stmt = stmt.where(WebridgeGroupInvitation.status.in_(STATUS_FILTER_GROUPS[normalized_status]))
    total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    paging = _page(total, page)

    records = list(
        db.scalars(
            stmt.order_by(
                WebridgeGroupInvitation.status.in_(("pending", "ready", "querying", "accepting")).desc(),
                WebridgeGroupInvitation.received_at.desc(),
                WebridgeGroupInvitation.id.desc(),
            )
            .limit(PAGE_SIZE)
            .offset(paging["offset"])
        ).all()
    )

    # 批量关联本地已同步群聊，避免 N+1 查询。
    room_lookup: dict[tuple[int, str], int] = {}
    room_pairs = {(int(r.channel_id), r.room_id) for r in records if r.room_id}
    if room_pairs:
        rooms = db.execute(
            select(Chatroom.id, Chatroom.channel_id, Chatroom.external_id).where(
                Chatroom.tenant_id == tenant_id,
                tuple_(Chatroom.channel_id, Chatroom.external_id).in_(list(room_pairs)),
            )
        ).all()
        for room_db_id, cid, ext_id in rooms:
            room_lookup[(int(cid), str(ext_id))] = int(room_db_id)

    rows: list[dict[str, Any]] = []
    for rec in records:
        ch_info = channel_map.get(int(rec.channel_id), {})
        status_label, status_tone = STATUS_META.get(rec.status, (rec.status, "pending"))
        room_db_id = room_lookup.get((int(rec.channel_id), rec.room_id)) if rec.room_id else None
        chatroom_url = f"/channels/{int(rec.channel_id)}/chatrooms/{room_db_id}" if room_db_id else ""
        can_query = can_query_row(
            rec,
            can_edit=can_edit,
            channel_usable=bool(ch_info.get("usable")),
            supports_query=bool(ch_info.get("supports_query")),
        )
        can_accept = can_accept_row(
            rec,
            can_edit=can_edit,
            channel_usable=bool(ch_info.get("usable")),
            supports_accept=bool(ch_info.get("supports_accept")),
        )
        channel_type = str(ch_info.get("channel_type") or "wechat_webridge")
        url_prefix = inbox_url_prefix(channel_type)
        rows.append({
            "id": int(rec.id),
            "channel_id": int(rec.channel_id),
            "channel_type": channel_type,
            "channel_name": ch_info.get("name", f"{channel_label(channel_type)} #{rec.channel_id}"),
            "message_id": rec.message_id,
            "inviter_external_id": rec.inviter_external_id,
            "inviter_name": rec.inviter_name or rec.inviter_external_id,
            "card_title": rec.card_title,
            "card_desc": rec.card_desc,
            "room_id": rec.room_id or "",
            "room_name": rec.room_name or "",
            "member_count": rec.member_count,
            "chatroom_url": chatroom_url,
            "status": rec.status,
            "status_label": status_label,
            "status_tone": status_tone,
            "restriction_code": rec.restriction_code or "",
            "error_code": rec.error_code or "",
            "error_message": rec.error_message or "",
            "warning": rec.warning or "",
            "received_at": rec.received_at,
            "checked_at": rec.checked_at,
            "accepted_at": rec.accepted_at,
            "can_query": can_query,
            "can_accept": can_accept,
            "query_url": f"/channels/{int(rec.channel_id)}/{url_prefix}/invitations/{int(rec.id)}/query",
            "accept_url": f"/channels/{int(rec.channel_id)}/{url_prefix}/invitations/{int(rec.id)}/accept",
            "disabled_reason": invitation_disabled_reason(
                rec,
                can_edit=can_edit,
                enabled=bool(ch_info.get("enabled")),
                has_owner=bool(ch_info.get("owner_account_id")),
                online=bool(ch_info.get("online")),
                supports_accept=bool(ch_info.get("supports_accept")),
                can_accept=can_accept,
                channel_type=channel_type,
            ),
        })

    return {
        "rows": rows,
        "channels": [
            {
                "id": item["id"],
                "name": item["name"],
                "online": item["online"],
                "supports_accept": item["supports_accept"],
                "supports_query": item["supports_query"],
            }
            for item in channel_views
        ],
        "channel_id": int(channel_id or 0),
        "status": normalized_status,
        "counts": counts,
        "paging": paging,
    }


def enqueue_invitation_action(
    db: Session,
    *,
    tenant_id: int,
    channel_id: int,
    invitation_id: int,
    action: str,
) -> tuple[Channel, WebridgeGroupInvitation, TaskJob]:
    """行锁认领邀请记录并入队 `get_group_invitation` 或 `accept_group_invitation`。

    调用方负责 `db.commit()` 并在提交后 `wakeup.notify(int(channel.id))`。
    """

    if action not in ("query", "accept"):
        raise InvitationActionError(400, "不支持的邀请操作类型")
    command_name = CMD_GET_INVITATION if action == "query" else CMD_ACCEPT_INVITATION

    channel = db.scalar(
        select(Channel)
        .join(Bot, Bot.id == Channel.bot_id)
        .where(
            Channel.id == channel_id,
            Channel.tenant_id == tenant_id,
            Bot.tenant_id == tenant_id,
            Channel.channel_type.in_(INBOX_CHANNEL_TYPES),
            Channel.deleted_at.is_(None),
            Bot.deleted_at.is_(None),
        )
        .with_for_update()
    )
    if channel is None:
        raise InvitationActionError(404, "未找到对应的账号渠道")
    label = channel_label(channel.channel_type)
    if not channel.is_enabled or channel.bot is None or not channel.bot.is_enabled:
        raise InvitationActionError(400, f"当前{label}账号已停用，无法执行操作")

    owner = channel_owner_account_id(channel)
    if not owner:
        raise InvitationActionError(400, f"{label}设备尚未完成账号注册，请稍后重试")

    row = db.scalar(
        select(WebridgeGroupInvitation)
        .where(
            WebridgeGroupInvitation.id == invitation_id,
            WebridgeGroupInvitation.tenant_id == tenant_id,
            WebridgeGroupInvitation.channel_id == channel.id,
            WebridgeGroupInvitation.owner_account_id == owner,
        )
        .with_for_update()
    )
    if row is None:
        raise InvitationActionError(404, "当前账号下未找到该入群邀请")

    if not channel_is_online(channel):
        if channel.channel_type == "wechat_gugatool":
            raise InvitationActionError(400, "咕嘎助手当前离线，请恢复连接后再操作")
        raise InvitationActionError(400, "微桥设备当前离线，请恢复连接后再操作")
    caps = channel_capabilities(channel)
    if command_name not in caps:
        action_label = "查询入群邀请" if action == "query" else "同意入群邀请"
        if channel.channel_type == "wechat_gugatool":
            raise InvitationActionError(400, f"手机端未声明{action_label}能力，请更新并重新连接咕嘎助手")
        raise InvitationActionError(400, f"设备未声明{action_label}能力，请更新并重新连接微桥")
    if not is_valid_invitation_message_id(row.message_id, channel.channel_type):
        if channel.channel_type == "wechat_gugatool":
            raise InvitationActionError(400, "邀请消息编号无效，无法下发命令")
        raise InvitationActionError(400, "邀请消息编号无效，无法向微桥下发命令")

    if action == "query":
        if not can_query_row(row, can_edit=True, channel_usable=True, supports_query=True):
            raise InvitationActionError(409, "当前邀请状态不支持刷新查询")
    else:
        if row.status in ("accepted", "unknown") or row.request_submitted:
            raise InvitationActionError(409, "该邀请已发起过同意提交，请点击刷新状态核实，禁止重复同意")
        if not can_accept_row(row, can_edit=True, channel_usable=True, supports_accept=True):
            raise InvitationActionError(409, "当前邀请状态不支持同意加入")

    # 协议硬约束：仅传 {"message_id": "<uint64 十进制字符串>"}，严禁数字型或附带 URL/ticket。
    if channel.channel_type == "wechat_gugatool":
        from app.services.guga_agent import service as guga_service

        job = guga_service.enqueue_command(
            db, channel, command_name=command_name,
            params={"message_id": str(row.message_id)}, priority=105, purpose="group_invitation",
        )
    else:
        job = service.enqueue_command(
            db,
            channel,
            command_name=command_name,
            args={"message_id": str(row.message_id)},
            priority=105,
        )
    job.max_attempts = 1
    job.related_type = RELATED_TYPE
    job.related_id = int(row.id)
    db.flush()

    row.status = "querying" if action == "query" else "accepting"
    row.active_job_id = int(job.id)
    row.last_action = action
    db.flush()
    return channel, row, job


def _sanitize_result_payload(value: Any) -> Any:
    """递归移除任务回报中可能存在的原始邀请 URL / ticket，避免落入 task_jobs.result_json。"""

    if isinstance(value, dict):
        return {
            key: _sanitize_result_payload(val)
            for key, val in value.items()
            if str(key).lower() not in _SENSITIVE_RESULT_KEYS
        }
    if isinstance(value, list):
        return [_sanitize_result_payload(item) for item in value]
    return value


def handle_command_result(
    db: Session,
    channel: Channel,
    job: TaskJob,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """处理 `get_group_invitation` / `accept_group_invitation` 手机回报并更新状态机。"""

    if job.status in {"completed", "failed"}:
        return {"ok": True, "deduplicated": True, "job_id": int(job.id), "status": job.status}

    data = parse_job_payload(job)
    command = as_object(data.get("command"))
    command_type = text(command.get("type") or command.get("command_name"))
    result = as_object(payload.get("result"))
    inner = as_object(result.get("result")) or result

    outer_ok = bool(payload["ok"]) if "ok" in payload else bool(result.get("ok"))
    inner_ok = outer_ok if "ok" not in inner else bool(inner.get("ok"))
    biz_status = text(inner.get("status")).lower()
    membership_verified = inner.get("membership_verified") is True
    request_submitted_flag = inner.get("request_submitted") is True

    warning_text = text(inner.get("warning"))[:512]
    restriction_code = text(inner.get("restriction_code"))[:64]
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
            select(WebridgeGroupInvitation)
            .where(
                WebridgeGroupInvitation.id == int(job.related_id),
                WebridgeGroupInvitation.tenant_id == channel.tenant_id,
                WebridgeGroupInvitation.channel_id == channel.id,
            )
            .with_for_update()
        )
        if job.related_id
        else None
    )

    now = now_shanghai()
    should_sync_groups = False
    job_succeeded = False

    if row is not None:
        row.checked_at = now
        if row.active_job_id == job.id:
            row.active_job_id = None

        room_id = text(inner.get("room_id") or inner.get("chatroom_id"))[:128]
        room_name = text(inner.get("room_name") or inner.get("group_name") or inner.get("nick_name"))[:255]
        member_count = _int_or_none(inner.get("member_count"))
        if room_id:
            row.room_id = room_id
        if room_name:
            row.room_name = room_name
        if member_count is not None and member_count >= 0:
            row.member_count = member_count

        # 普通 warning（如平台安全提示）仅展示，绝不误判为失败或受限。
        row.warning = warning_text or None
        if request_submitted_flag:
            row.request_submitted = True
        if membership_verified:
            row.membership_verified = True

        # 微桥/咕嘎助手手机端同意成功后可能返回 status=accepted + membership_verified=true，
        # 或带 already_joined=true；只要成员身份已核实就应直接落为已入群。
        confirmed_joined = outer_ok and inner_ok and (
            ((biz_status in ("joined", "accepted", "already_joined")) and membership_verified)
            or biz_status == "already_joined"
        )
        if confirmed_joined:
            already_joined = biz_status == "already_joined" or inner.get("already_joined") is True
            row.status = "already_joined" if already_joined else "joined"
            row.membership_verified = True
            if command_type == CMD_ACCEPT_INVITATION or row.accepted_at is None:
                row.accepted_at = now
            row.restriction_code = None
            row.error_code = None
            row.error_message = None
            should_sync_groups = True
            job_succeeded = True
        elif outer_ok and inner_ok and (
            biz_status == "accepted" or (biz_status == "joined" and not membership_verified)
        ):
            # 微信已确认接受但成员核实未完成：禁止再次同意，仅允许刷新状态。
            row.status = "accepted"
            row.request_submitted = True
            if row.accepted_at is None:
                row.accepted_at = now
            row.restriction_code = None
            row.error_code = None
            row.error_message = None
            job_succeeded = True
        elif biz_status == "restricted" or (not outer_ok and restriction_code):
            row.status = "restricted"
            row.restriction_code = restriction_code or None
            row.error_code = error_code or None
            row.error_message = error_message or None
            job_succeeded = False
        elif outer_ok and inner_ok and biz_status in ("ready", "can_accept", "") and command_type == CMD_GET_INVITATION:
            # 若此前已提交过同意，刷新未确认入群时保持 accepted/unknown，绝不退回为可重复同意。
            if row.request_submitted:
                row.status = "accepted" if row.accepted_at is not None else "unknown"
            else:
                row.status = "ready"
            row.restriction_code = None
            row.error_code = None
            row.error_message = None
            job_succeeded = True
        elif biz_status == "unknown" or error_code == "RESULT_UNKNOWN":
            # 微桥 8080 协议中 status=unknown 时 ok=false，必须先于 failed 分支处理并锁死重复同意。
            row.status = "unknown"
            if command_type == CMD_ACCEPT_INVITATION:
                row.request_submitted = True
            row.restriction_code = restriction_code or None
            row.error_code = error_code or "RESULT_UNKNOWN"
            row.error_message = error_message or "同意加群结果未确认，请点击刷新状态核实"
            job_succeeded = False
        elif biz_status == "failed" or not outer_ok or not inner_ok:
            if command_type == CMD_GET_INVITATION and row.request_submitted:
                # 已提交过同意的记录在刷新失败时保留原已提交态，绝不降级为 failed。
                row.status = "accepted" if row.accepted_at is not None else "unknown"
            elif (
                command_type == CMD_ACCEPT_INVITATION
                and biz_status == ""
                and error_code not in TERMINAL_FAILED_CODES
                and not restriction_code
            ):
                # accept 收到非明确前置拒绝/失败的异常回报，保守置 unknown 防止重复同意。
                row.status = "unknown"
                row.request_submitted = True
            else:
                row.status = "failed"
            row.restriction_code = restriction_code or None
            row.error_code = error_code or None
            row.error_message = error_message or "微桥执行失败"
            job_succeeded = False
        else:
            # 未知返回结构：accept 动作一律置 unknown 并锁死重试，避免重复提交。
            if command_type == CMD_ACCEPT_INVITATION:
                row.status = "unknown"
                row.request_submitted = True
            else:
                row.status = "unknown" if row.request_submitted else "ready"
            job_succeeded = outer_ok and inner_ok

        if should_sync_groups:
            group_sync.request_group_sync(
                db,
                channel,
                reason="accept_group_invitation",
                min_gap_seconds=0,
            )
    else:
        job_succeeded = outer_ok and inner_ok

    sanitized_envelope = _sanitize_result_payload(payload)
    if job_succeeded:
        complete_job(db, job, result={"webridge": sanitized_envelope})
        if should_sync_groups:
            wakeup.notify(int(channel.id), 1.0)
        logger.info(
            "webridge group invitation command completed",
            extra={
                "channel_id": int(channel.id),
                "job_id": int(job.id),
                "command": command_type,
                "invitation_id": int(row.id) if row is not None else None,
                "invitation_status": row.status if row is not None else "",
            },
        )
        return {"ok": True, "job_id": int(job.id), "status": "completed"}

    fail_reason = error_message or error_code or biz_status or "webridge_command_failed"
    fail_job_terminal(db, job, error_message=fail_reason, result={"webridge": sanitized_envelope})
    logger.warning(
        "webridge group invitation command failed",
        extra={
            "channel_id": int(channel.id),
            "job_id": int(job.id),
            "command": command_type,
            "invitation_id": int(row.id) if row is not None else None,
            "invitation_status": row.status if row is not None else "",
            "error_code": error_code or restriction_code,
        },
    )
    return {"ok": True, "job_id": int(job.id), "status": "failed"}


def handle_command_timeout(db: Session, channel: Channel, job: TaskJob) -> None:
    """超时回收挂钩：`accept_group_invitation` 超时必须置 `unknown` 且禁止再次同意。

    由 `service.reap_stale_commands` 在同一事务中调用。
    """

    if not job.related_id:
        return
    row = db.scalar(
        select(WebridgeGroupInvitation)
        .where(
            WebridgeGroupInvitation.id == int(job.related_id),
            WebridgeGroupInvitation.tenant_id == channel.tenant_id,
            WebridgeGroupInvitation.channel_id == channel.id,
        )
        .with_for_update()
    )
    if row is None or row.active_job_id != job.id:
        return
    data = parse_job_payload(job)
    command = as_object(data.get("command"))
    command_type = text(command.get("type") or command.get("command_name"))
    row.active_job_id = None
    row.checked_at = now_shanghai()
    row.error_code = "COMMAND_TIMEOUT"
    if command_type == CMD_ACCEPT_INVITATION or row.status == "accepting":
        row.status = "unknown"
        row.request_submitted = True
        row.error_message = "同意加群等待手机响应超时，请点击刷新状态核实，禁止重复同意"
    else:
        row.status = "unknown" if row.request_submitted else "failed"
        row.error_message = "查询入群邀请等待手机响应超时，请稍后重试"

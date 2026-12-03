"""跨群聊天防环路与指令隔离判定。

保证两点核心产品边界：
1. 不跨群触发指令：源群触发了群功能、插件、AI 或带指令前缀/@机器人的消息不转发；
   目标群收到的跨群转发回显消息在分发入口即被识别为回显，不进入插件、群功能或 AI。
2. 多账号防死循环：除平台自发消息拦截外，还识别同租户下所有已绑定渠道的机器人账号 ID、
   跨群前缀标记与短时间窗内容指纹，杜绝多机器人同群时互相转发形成消息风暴。
"""

from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.tenant_context import require_tenant_id
from app.core.time import now_shanghai
from app.models.entities import Channel, Chatroom
from app.models.group_relay import GroupRelayMember, GroupRelayRecord, GroupRelayRoom
from app.services.self_sent import is_self_sent


RELAY_PREFIXES = ("[跨群]", "[群桥]")
DEFAULT_PREFIX_TEMPLATE = "[跨群] {sender} ({group})："
COMMAND_LEADING_CHARS = ("/", "#", "!", "！")
DEDUPE_WINDOW_SECONDS = 90


def _safe_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def tenant_bot_account_ids(db: Session) -> set[str]:
    """收集当前租户下所有未删除渠道的已知机器人外部账号 ID，避免同租户多账号在群内互转。"""

    tenant_id = require_tenant_id()
    channels = db.scalars(
        select(Channel).where(
            Channel.tenant_id == tenant_id,
            Channel.deleted_at.is_(None),
        )
    ).all()
    account_ids: set[str] = set()
    for channel in channels:
        runtime = _safe_json_dict(channel.runtime_info_json)
        adapter = _safe_json_dict(channel.adapter_config_json)
        nested_sources = [
            runtime,
            runtime.get("webridge") if isinstance(runtime.get("webridge"), dict) else {},
            runtime.get("guga") if isinstance(runtime.get("guga"), dict) else {},
            runtime.get("ipad") if isinstance(runtime.get("ipad"), dict) else {},
            runtime.get("account") if isinstance(runtime.get("account"), dict) else {},
            adapter,
        ]
        for source in nested_sources:
            for key in ("account_id", "wxid", "self_id", "bot_wxid", "user_id", "bot_user_id", "login_wxid"):
                value = str(source.get(key) or "").strip()
                if value:
                    account_ids.add(value)
    return account_ids


def static_prefix_marker(prefix_template: str) -> str:
    """提取自定义前缀模板在首个变量前的静态标识，用于识别房间自带的转发前缀。"""

    raw = str(prefix_template or "").strip()
    if not raw:
        return "[跨群]"
    first_var = len(raw)
    for token in ("{sender}", "{group}"):
        pos = raw.find(token)
        if pos != -1 and pos < first_var:
            first_var = pos
    marker = raw[:first_var].strip()
    return marker if len(marker) >= 2 else "[跨群]"


def build_relay_fingerprint(
    room_id: int,
    message_type: str,
    *,
    content: str = "",
    media_key: str = "",
) -> str:
    """按房间、类型和规范化核心内容生成短窗口防环路指纹。"""

    normalized_type = str(message_type or "text").strip().lower() or "text"
    normalized_body = " ".join(str(content or "").strip().split())[:240]
    normalized_media = str(media_key or "").strip()[:160]
    raw = f"{int(room_id)}|{normalized_type}|{normalized_body}|{normalized_media}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _extract_event_fields(normalized_event: Mapping[str, Any]) -> tuple[str, str, str, dict[str, Any]]:
    message = normalized_event.get("message") if isinstance(normalized_event.get("message"), Mapping) else {}
    details = normalized_event.get("details") if isinstance(normalized_event.get("details"), Mapping) else {}
    message_type = str(message.get("message_type") or "text").strip().lower() or "text"
    content = str(message.get("content") or "").strip()
    sender_id = str(message.get("sender_id") or "").strip()
    return message_type, content, sender_id, dict(details)


def _media_dedupe_key(details: Mapping[str, Any]) -> str:
    media = details.get("media") if isinstance(details.get("media"), Mapping) else {}
    for key in ("image_md5", "app_msg_url", "emoji_cdn_url", "voice_url", "image_mid_url"):
        val = str(media.get(key) or "").strip()
        if val:
            return val
    return ""


def _resolve_chatroom_for_event(
    db: Session,
    channel: Channel,
    normalized_event: Mapping[str, Any],
) -> Chatroom | None:
    conversation = normalized_event.get("conversation") if isinstance(normalized_event.get("conversation"), Mapping) else {}
    if str(conversation.get("chat_type") or "").strip().lower() != "group":
        return None
    external_id = str(conversation.get("external_id") or "").strip()
    if not external_id:
        return None
    return db.scalar(
        select(Chatroom).where(
            Chatroom.tenant_id == int(channel.tenant_id),
            Chatroom.channel_id == int(channel.id),
            Chatroom.external_id == external_id,
        )
    )


def is_relay_echo(
    db: Session,
    channel: Channel,
    normalized_event: Mapping[str, Any],
    *,
    chatroom: Chatroom | None = None,
) -> bool:
    """判断入站群消息是否为跨群转发回显。

    命中回显时，主调度链将直接跳过群功能、插件、AI 与二次转发，
    确保被转发到目标群的消息绝不会在目标群触发任何指令或形成转发环路。
    """

    if is_self_sent(normalized_event):
        return True
    message_type, content, sender_id, details = _extract_event_fields(normalized_event)
    # 1. 文本前缀直接命中跨群标记
    if content and any(content.startswith(prefix) for prefix in RELAY_PREFIXES):
        return True

    target_room = chatroom or _resolve_chatroom_for_event(db, channel, normalized_event)
    if target_room is None:
        return False

    membership = db.scalar(
        select(GroupRelayMember).where(
            GroupRelayMember.tenant_id == int(channel.tenant_id),
            GroupRelayMember.chatroom_id == int(target_room.id),
        )
    )
    if membership is None:
        return False
    room = db.get(GroupRelayRoom, int(membership.room_id))
    if room is None:
        return False

    # 2. 命中当前房间自定义前缀
    custom_marker = static_prefix_marker(room.prefix_template)
    if content and custom_marker and content.startswith(custom_marker):
        return True

    # 3. 发送者是同租户下另一台机器人的账号 ID（典型于多机器人同群互联）
    if sender_id and sender_id in tenant_bot_account_ids(db):
        return True

    # 4. 短时间窗内同房间其他群刚向本房间发过相同指纹的消息（覆盖无前缀的媒体/卡片转发回流）
    cutoff = now_shanghai() - timedelta(seconds=DEDUPE_WINDOW_SECONDS)
    media_key = _media_dedupe_key(details)
    candidates = [build_relay_fingerprint(int(room.id), message_type, content=content, media_key=media_key)]
    if media_key:
        candidates.append(build_relay_fingerprint(int(room.id), message_type, content="", media_key=media_key))
    matched_record = db.scalar(
        select(GroupRelayRecord.id).where(
            GroupRelayRecord.tenant_id == int(channel.tenant_id),
            GroupRelayRecord.room_id == int(room.id),
            GroupRelayRecord.source_chatroom_id != int(target_room.id),
            GroupRelayRecord.fingerprint.in_(candidates),
            GroupRelayRecord.created_at >= cutoff,
        ).limit(1)
    )
    return matched_record is not None


def should_skip_as_command(
    normalized_event: Mapping[str, Any],
    *,
    executed_features: list[str] | tuple[str, ...],
    dispatch_report: Any,
    skip_commands: bool,
) -> tuple[bool, str]:
    """判断源群消息是否属于指令/自动化触发，命中时仅在源群处理、不跨群转发。"""

    if executed_features:
        return True, "group_feature_consumed"
    if dispatch_report is not None:
        matched_plugins = tuple(getattr(dispatch_report, "matched_plugin_codes", ()) or ())
        if matched_plugins:
            return True, "plugin_matched"
    if not skip_commands:
        return False, ""
    message_type, content, _sender_id, details = _extract_event_fields(normalized_event)
    if details.get("mentioned_self"):
        return True, "mentioned_bot"
    if message_type in {"text", "quote"} and content:
        if content[0] in COMMAND_LEADING_CHARS:
            return True, "command_prefix"
    return False, ""

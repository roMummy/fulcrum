"""跨群聊天完整消息转发引擎。

支持：
- 同租户跨机器人 / 跨账号 / 跨渠道多群互通；
- 文字、引用回复、链接卡片、图片、视频、语音、表情、文件全类型转发；
- 同微桥渠道优先使用原生 forward_message（零上行中转、保真度最高），
  跨账号/跨渠道与语音则复用平台 message_media 按需拉取 + outbound_files/base64 转发，
  若原媒体暂未传回则入队异步等待任务，不阻塞主调度线程；
- 目标群尚未产生会话记录时自动补建 Conversation，避免新同步群静默漏发。
"""

from __future__ import annotations

import base64
import html as html_module
import re
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.settings import settings
from app.core.time import ensure_shanghai_datetime, now_shanghai
from app.models.entities import Channel, Chatroom, ChatroomMember, Conversation, Message, MessageAttachment, TaskJob
from app.models.group_relay import GroupRelayMember, GroupRelayRecord, GroupRelayRoom
from app.services import media_files, message_media, outbound_files
from app.services.group_relay.anti_loop import (
    DEFAULT_PREFIX_TEMPLATE,
    RELAY_PREFIXES,
    build_relay_fingerprint,
    is_relay_echo,
    should_skip_as_command,
    static_prefix_marker,
)
from app.services.message_actions import quote_payload_for
from app.services.message_view import REFER_LABELS, describe as describe_message, parse_quote_payload
from app.services.task_queue import enqueue_job
from app.services.workwechat_cloud_poll import notify_cloud_job_enqueued, resolve_outbound_job_type

logger = get_logger(__name__)

GROUP_RELAY_MEDIA_JOB = "group_relay_media"

TEXT_TYPES = {"text", "quote"}
LINK_TYPES = {"link", "app"}
MEDIA_TYPES = {"image", "video", "voice", "emoji", "file"}
SUPPORTED_RELAY_TYPES = TEXT_TYPES | LINK_TYPES | MEDIA_TYPES

MEDIA_LABELS = {
    "image": "图片",
    "video": "视频",
    "voice": "语音",
    "emoji": "表情",
    "file": "文件",
    "link": "链接卡片",
}

# 跨账号拉取媒体转存单文件体积上限，防止超大文件占满内存或阻塞队列。
MEDIA_MAX_BYTES = {
    "image": 16 * 1024 * 1024,
    "emoji": 8 * 1024 * 1024,
    "voice": 10 * 1024 * 1024,
    "video": 40 * 1024 * 1024,
    "file": 25 * 1024 * 1024,
}
MEDIA_WAIT_INTERVAL_SECONDS = 3
MEDIA_WAIT_TIMEOUT_SECONDS = 90


def _xml_tag(xml_text: str, tag: str) -> str:
    if not xml_text:
        return ""
    match = re.search(rf"<{tag}>(?:<!\[CDATA\[(.*?)\]\]>|(.*?))</{tag}>", xml_text, flags=re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    raw = match.group(1) if match.group(1) is not None else (match.group(2) or "")
    return html_module.unescape(raw).strip()


def _extract_link_info(content: str, details: Mapping[str, Any]) -> dict[str, str]:
    xml_text = str(details.get("content_xml") or content or "")
    media = details.get("media") if isinstance(details.get("media"), Mapping) else {}
    url = str(media.get("app_msg_url") or _xml_tag(xml_text, "url") or "").strip()
    title = _xml_tag(xml_text, "title")
    description = _xml_tag(xml_text, "des")
    thumb_url = str(media.get("app_thumb_url") or _xml_tag(xml_text, "thumburl") or "").strip()
    if not title and content and not content.lstrip().startswith("<"):
        title = content.strip()[:200]
    return {
        "title": title[:200],
        "description": description[:500],
        "url": url,
        "thumb_url": thumb_url,
    }


def _resolve_sender_name(
    db: Session,
    chatroom: Chatroom,
    message: Message | None,
    normalized_event: Mapping[str, Any],
) -> str:
    msg_event = normalized_event.get("message") if isinstance(normalized_event.get("message"), Mapping) else {}
    sender_id = str((message.sender_id if message else None) or msg_event.get("sender_id") or "").strip()
    if sender_id:
        member = db.scalar(
            select(ChatroomMember).where(
                ChatroomMember.tenant_id == int(chatroom.tenant_id),
                ChatroomMember.chatroom_id == int(chatroom.id),
                ChatroomMember.member_external_id == sender_id,
            )
        )
        if member is not None:
            for candidate in (member.display_name, member.nickname):
                cleaned = str(candidate or "").strip()
                if cleaned and cleaned != sender_id:
                    return cleaned
    fallback = str((message.sender_name if message else None) or msg_event.get("sender_name") or sender_id or "群成员").strip()
    return fallback or "群成员"


def _format_prefix(room: GroupRelayRoom, sender_name: str, source_group_name: str) -> str:
    template = str(room.prefix_template or DEFAULT_PREFIX_TEMPLATE).strip() or DEFAULT_PREFIX_TEMPLATE
    group_label = source_group_name if room.show_source_group else ""
    prefix = template.replace("{sender}", sender_name).replace("{group}", group_label)
    if not room.show_source_group:
        # 隐藏来源群名时，把默认模板里残留的空括号清理干净，例如 "[跨群] 张三 ()：" -> "[跨群] 张三："
        prefix = prefix.replace(" ()", "").replace("()", "").replace("（）", "").replace("来自 ：", "：").strip()
    marker = static_prefix_marker(template)
    if marker and not prefix.startswith(marker):
        prefix = f"{marker} {prefix}"
    return prefix


def _format_media_header(
    room: GroupRelayRoom,
    sender_name: str,
    source_group_name: str,
    message_type: str,
    suffix: str = "",
    *,
    verb: str = "发送了",
) -> str:
    prefix = _format_prefix(room, sender_name, source_group_name).rstrip("：: ")
    label = MEDIA_LABELS.get(message_type, message_type)
    if suffix:
        return f"{prefix} {verb}{label}：{suffix}"
    return f"{prefix} {verb}{label}"


def _ensure_target_conversation(db: Session, channel: Channel, chatroom: Chatroom) -> Conversation:
    """目标群尚无会话记录时按需创建，确保新同步群不会因缺少 Conversation 静默漏转。"""

    conversation = db.scalar(
        select(Conversation).where(
            Conversation.tenant_id == int(channel.tenant_id),
            Conversation.channel_id == int(channel.id),
            Conversation.external_id == str(chatroom.external_id),
            Conversation.chat_type == "group",
        )
    )
    if conversation is not None:
        return conversation
    conversation = Conversation(
        tenant_id=int(channel.tenant_id),
        bot_id=int(channel.bot_id),
        channel_id=int(channel.id),
        channel_type=str(channel.channel_type),
        external_id=str(chatroom.external_id),
        chat_type="group",
        title=str(chatroom.remark or chatroom.name or chatroom.external_id)[:255],
    )
    db.add(conversation)
    db.flush()
    return conversation


def _load_target_members(
    db: Session,
    *,
    room: GroupRelayRoom,
    source_chatroom_id: int,
) -> list[tuple[GroupRelayMember, Chatroom, Channel]]:
    rows = db.execute(
        select(GroupRelayMember, Chatroom, Channel)
        .join(Chatroom, Chatroom.id == GroupRelayMember.chatroom_id)
        .join(Channel, Channel.id == Chatroom.channel_id)
        .where(
            GroupRelayMember.tenant_id == int(room.tenant_id),
            GroupRelayMember.room_id == int(room.id),
            GroupRelayMember.chatroom_id != int(source_chatroom_id),
            GroupRelayMember.can_receive.is_(True),
            Chatroom.is_active.is_(True),
            Chatroom.status != "left",
            Channel.deleted_at.is_(None),
            Channel.is_enabled.is_(True),
        )
        .order_by(GroupRelayMember.id.asc())
    ).all()
    return [(member, chatroom, channel) for member, chatroom, channel in rows]


def _enqueue_target_payloads(
    db: Session,
    *,
    target_channel: Channel,
    target_conversation: Conversation,
    payloads: list[dict[str, Any]],
    record_id: int,
) -> list[int]:
    """跨群聊天为平台原生能力，直接按目标渠道类型入队，不受单个插件作用域开关限制。

    微桥渠道通过 enqueue_message_command 生成原生 command 信封，才能完整支持
    forward_message、send_image、send_emoji、send_voice、send_video_from_url 等全类型命令。
    """

    job_ids: list[int] = []
    for item in payloads:
        enriched = {
            **item,
            "external_id": str(target_conversation.external_id),
            "receiver_id": str(target_conversation.external_id),
            "chat_type": "group",
        }
        if target_channel.channel_type == "wechat_webridge":
            from app.services.wechat_webridge.service import enqueue_message_command

            job = enqueue_message_command(db, target_channel, target_conversation, enriched)
            job.related_type = "group_relay_record"
            job.related_id = int(record_id)
            job.priority = 95
            db.flush()
            job_ids.append(int(job.id))
            continue
        job = enqueue_job(
            db,
            job_type=resolve_outbound_job_type(target_channel),
            payload={
                "channel_id": int(target_channel.id),
                "conversation_id": int(target_conversation.id),
                "payload": enriched,
                "plugin_code": "",
            },
            priority=95,
            related_type="group_relay_record",
            related_id=int(record_id),
        )
        notify_cloud_job_enqueued(target_channel, job)
        job_ids.append(int(job.id))
    return job_ids


def _can_native_webridge_forward(
    source_channel: Channel,
    target_channel: Channel,
    message_type: str,
    source_message: Message | None,
) -> bool:
    """同微桥账号内图片/视频/表情/文件/链接卡片可直接走协议原生 forward_message。"""

    return (
        source_channel.channel_type == "wechat_webridge"
        and target_channel.channel_type == "wechat_webridge"
        and int(source_channel.id) == int(target_channel.id)
        and message_type in {"image", "video", "emoji", "file", "link"}
        and source_message is not None
        and bool(str(source_message.external_message_id or "").strip())
    )


def _read_downloaded_attachment(db: Session, source_message: Message) -> tuple[bytes, str, str] | None:
    """读取已完成下载的入站附件字节；严格校验租户、渠道目录与体积边界。"""

    state = message_media.status(db, source_message)
    if state.get("state") != "ready" or not state.get("attachment_id"):
        return None
    attachment = db.get(MessageAttachment, int(state["attachment_id"]))
    if (
        attachment is None
        or int(attachment.tenant_id) != int(source_message.tenant_id)
        or int(attachment.message_id or 0) != int(source_message.id)
        or attachment.status != "downloaded"
        or not attachment.storage_path
    ):
        return None
    root = Path(settings.data_dir) / "inbound_media" / f"channel_{int(attachment.channel_id)}"
    try:
        path = media_files.owned_file(attachment.storage_path, root)
        if path.stem != f"attachment_{int(attachment.id)}":
            return None
        limit = MEDIA_MAX_BYTES.get(str(source_message.message_type or ""), 16 * 1024 * 1024)
        size = path.stat().st_size
        if size <= 0 or size > limit:
            return None
        raw = path.read_bytes()
    except (OSError, ValueError):
        return None
    mime_type = str(attachment.mime_type or "").strip() or "application/octet-stream"
    return raw, path.name, mime_type


def _build_cross_channel_media_payloads(
    *,
    room: GroupRelayRoom,
    sender_name: str,
    source_group_name: str,
    message_type: str,
    target_channel: Channel,
    media_bytes: bytes,
    file_name: str,
    mime_type: str,
    source_message_id: int | None,
    header_payload: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """根据目标渠道协议构造标准媒体转发载荷；渠道不支持或缺少公开地址时降级为清晰文字说明。"""

    header_item: dict[str, Any] = (
        dict(header_payload)
        if header_payload
        else {"message_type": "text", "content": _format_media_header(room, sender_name, source_group_name, message_type)}
    )
    header = str(header_item.get("content") or "")
    channel_type = str(target_channel.channel_type or "").strip().lower()
    public_base = str(settings.public_base_url or "").strip().rstrip("/")

    # 需要文件 URL 的协议（微桥、咕嘎助手、企微等）统一通过 outbound_files 落盘并生成租户隔离分享地址
    if channel_type in {"wechat_webridge", "wechat_gugatool", "workwechat", "wechat_winauto"}:
        if not public_base:
            return [{**header_item, "content": f"{header}（未配置 PUBLIC_BASE_URL，暂以文字提示）"}]
        stored = outbound_files.store_outbound_upload(
            tenant_id=int(target_channel.tenant_id),
            channel_id=int(target_channel.id),
            file_name=file_name,
            content=media_bytes,
            content_type=mime_type,
            message_type=message_type,
            provenance={"origin": "sent", "source_message_id": source_message_id},
        )
        file_url = f"{public_base}/outbound-files/{int(target_channel.id)}/{stored['share_id']}/{quote(stored['file_name'])}"
        url_key = {
            "image": "image_url",
            "voice": "voice_url",
            "video": "video_url",
            "emoji": "emoji",
            "file": "file_url",
        }[message_type]
        media_payload: dict[str, Any] = {"message_type": message_type, url_key: file_url}
        if message_type == "file":
            media_payload["file_name"] = stored["file_name"]
        return [header_item, media_payload]

    if channel_type == "wechat_ipad":
        encoded = base64.b64encode(media_bytes).decode("ascii")
        if message_type == "image":
            return [header_item, {"message_type": "image", "base64": encoded}]
        if message_type == "emoji":
            return [header_item, {"message_type": "emoji", "emoji_base64": encoded}]
        if message_type == "video":
            return [header_item, {"message_type": "video", "video_base64": encoded}]
        if message_type == "voice":
            return [header_item, {"message_type": "voice", "base64": encoded}]
        if message_type == "file" and public_base:
            stored = outbound_files.store_outbound_upload(
                tenant_id=int(target_channel.tenant_id),
                channel_id=int(target_channel.id),
                file_name=file_name,
                content=media_bytes,
                content_type=mime_type,
                message_type="file",
                provenance={"origin": "sent", "source_message_id": source_message_id},
            )
            file_url = f"{public_base}/outbound-files/{int(target_channel.id)}/{stored['share_id']}/{quote(stored['file_name'])}"
            return [header_item, {"message_type": "file", "file_name": stored["file_name"], "file_url": file_url}]
        return [{**header_item, "content": f"{header}（当前渠道暂不支持该媒体直传）"}]

    if channel_type == "telegram":
        if message_type == "image":
            encoded = base64.b64encode(media_bytes).decode("ascii")
            return [{"message_type": "image", "base64": encoded, "content": header}]
        return [{**header_item, "content": f"{header}（Telegram 暂不支持该媒体类型，已转为提示）"}]

    # simulator / openclaw 等纯文本或演示渠道降级为完整提示
    return [header_item]


def _build_link_payloads(
    *,
    room: GroupRelayRoom,
    sender_name: str,
    source_group_name: str,
    source_channel: Channel,
    target_channel: Channel,
    source_message: Message | None,
    link_info: Mapping[str, str],
) -> list[dict[str, Any]]:
    title = str(link_info.get("title") or "").strip()
    url = str(link_info.get("url") or "").strip()
    description = str(link_info.get("description") or "").strip()
    thumb_url = str(link_info.get("thumb_url") or "").strip()
    header = _format_media_header(room, sender_name, source_group_name, "link", title)

    if _can_native_webridge_forward(source_channel, target_channel, "link", source_message):
        return [
            {"message_type": "text", "content": header},
            {"message_type": "forward", "message_id": str(source_message.external_message_id)},
        ]
    if url and target_channel.channel_type in {"wechat_webridge", "wechat_ipad", "wechat_gugatool"}:
        return [
            {"message_type": "text", "content": _format_media_header(room, sender_name, source_group_name, "link")},
            {
                "message_type": "link",
                "link_title": title or url,
                "link_url": url,
                "link_description": description,
                "thumb_url": thumb_url,
            },
        ]
    fallback = f"{header}\n{url}" if url else header
    return [{"message_type": "text", "content": fallback}]


_XML_ATTR_RE = re.compile(r'\b(aeskey|md5)\s*=\s*"([^"]+)"', flags=re.IGNORECASE)
# 部分微信客户端引用表情时 refermsg.content 为冒号分隔格式，如 "wxid:ts:0:<32位hex md5>::0"
_COLON_MD5_RE = re.compile(r"(?:^|:)([0-9a-f]{32})(?:$|:)", flags=re.IGNORECASE)
# 微信 8.0.x 引用消息并回复表情/图片时，会在 XML 尾部附带 <extcommoninfo><refermsg><svrid>...</svrid>
_EXT_REFER_SVRID_RE = re.compile(
    r"<extcommoninfo>[\s\S]*?<refermsg>[\s\S]*?<svrid>\s*(\d+)\s*</svrid>",
    flags=re.IGNORECASE,
)
_MESSAGE_TYPE_TO_REF_TYPE = {
    "text": 1,
    "quote": 1,
    "image": 3,
    "voice": 34,
    "video": 43,
    "emoji": 47,
    "link": 49,
    "app": 49,
    "file": 49,
}
_QUOTE_LOOKUP_WINDOW_DAYS = 7
_QUOTE_LOOKUP_LIMIT = 200
_NATIVE_QUOTE_CHANNELS = {"wechat_webridge", "wechat_gugatool", "wechat_ipad"}


def _extract_media_refer_svrid(content: str, details: Mapping[str, Any], source_message: Message | None) -> str:
    """从表情/图片等媒体消息 XML 尾部提取微信 8.0.x 嵌入的被引用原消息 svrid。"""

    direct = str(details.get("quote_message_id") or "").strip()
    if direct.isdigit():
        return direct
    for candidate in (
        details.get("content_xml"),
        content,
        source_message.content if source_message is not None else "",
    ):
        text = str(candidate or "")
        if not text or "refermsg" not in text.lower():
            continue
        match = _EXT_REFER_SVRID_RE.search(text)
        if match:
            return match.group(1).strip()
    return ""


def _build_media_quote_payload(
    db: Session,
    *,
    source_chatroom: Chatroom,
    source_conversation: Conversation,
    ref_svrid: str,
) -> dict[str, Any]:
    """根据 svrid 在来源群查出被引用消息，组装与文本引用一致的 quote_payload 以复用跨群目标匹配。"""

    if not ref_svrid:
        return {}
    referenced = db.scalar(
        select(Message)
        .where(
            Message.tenant_id == int(source_conversation.tenant_id),
            Message.conversation_id == int(source_conversation.id),
            Message.external_message_id == str(ref_svrid),
        )
        .order_by(Message.id.desc())
    )
    if referenced is None:
        return {}
    msg_type = str(referenced.message_type or "text").strip().lower()
    ref_type = _MESSAGE_TYPE_TO_REF_TYPE.get(msg_type, 0)
    ref_content = str(referenced.content or "").strip()
    if msg_type == "quote" and ref_content.lstrip().startswith("<"):
        nested = parse_quote_payload(ref_content) or {}
        if nested.get("title"):
            ref_content = str(nested["title"]).strip()
    ref_name = _resolve_sender_name(db, source_chatroom, referenced, {})
    return {
        "ref_type": ref_type,
        "ref_content": ref_content,
        "ref_name": ref_name,
    }


def _build_media_header_payload(
    db: Session,
    *,
    room: GroupRelayRoom,
    sender_name: str,
    source_group_name: str,
    message_type: str,
    target_channel: Channel,
    target_conversation: Conversation,
    media_quote_payload: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构造媒体转发前置提示项；若源媒体带引用，优先在目标群原生引用原消息，否则附加简洁引用摘要。"""

    if media_quote_payload and room.relay_quote:
        reply_header = _format_media_header(room, sender_name, source_group_name, message_type, verb="回复了")
        native_quote = _resolve_target_quote_fields(
            db,
            target_channel=target_channel,
            target_conversation=target_conversation,
            quote_payload=media_quote_payload,
        )
        if native_quote:
            return {"message_type": "text", "content": reply_header, **native_quote}
        ref_snippet = _format_quote_ref_snippet(media_quote_payload)
        if ref_snippet:
            ref_sender = str(
                media_quote_payload.get("ref_name")
                or media_quote_payload.get("ref_sender")
                or media_quote_payload.get("display_name")
                or ""
            ).strip()
            ref_line = f"> 引用 {ref_sender}：{ref_snippet}" if ref_sender else f"> 引用：{ref_snippet}"
            return {"message_type": "text", "content": f"{reply_header}\n{ref_line}"}
        return {"message_type": "text", "content": reply_header}
    return {
        "message_type": "text",
        "content": _format_media_header(room, sender_name, source_group_name, message_type),
    }


def _extract_media_keys(xml_text: str, extra: Mapping[str, Any] | None = None) -> tuple[str, str]:
    """从图片/表情/视频 XML 或冒号分隔的表情引用串中提取 (aeskey, md5) 用于跨群原消息精准匹配。"""

    aeskey = ""
    md5 = ""
    if isinstance(extra, Mapping):
        aeskey = str(extra.get("aeskey") or "").strip().lower()
        md5 = str(extra.get("md5") or "").strip().lower()
    if xml_text:
        unescaped = html_module.unescape(str(xml_text)).strip()
        for key, value in _XML_ATTR_RE.findall(unescaped):
            low_key = key.lower()
            low_val = value.strip().lower()
            if low_key == "aeskey" and not aeskey and low_val:
                aeskey = low_val
            elif low_key == "md5" and not md5 and low_val:
                md5 = low_val
        if not md5 and not unescaped.startswith("<"):
            colon_match = _COLON_MD5_RE.search(unescaped)
            if colon_match:
                md5 = colon_match.group(1).lower()
    return aeskey, md5


def _strip_relay_prefix(text_body: str) -> str:
    """剥离跨群转发头（如 '[跨群] 水牛 [1群]：正文' -> '正文'），用于双向匹配被引用文字。"""

    cleaned = str(text_body or "").strip()
    if not cleaned:
        return ""
    if any(cleaned.startswith(prefix) for prefix in RELAY_PREFIXES):
        for sep in ("：", ":"):
            idx = cleaned.find(sep)
            if idx != -1:
                return cleaned[idx + 1:].strip()
    return cleaned


def _resolve_target_quote_fields(
    db: Session,
    *,
    target_channel: Channel,
    target_conversation: Conversation,
    quote_payload: Mapping[str, Any],
) -> dict[str, Any] | None:
    """按媒体指纹（aeskey/md5）或正文在目标群双向推算对应的微信消息号，返回原生引用字段。"""

    if str(target_channel.channel_type or "").strip().lower() not in _NATIVE_QUOTE_CHANNELS:
        return None
    try:
        ref_type = int(quote_payload.get("ref_type") or 0)
    except (TypeError, ValueError):
        ref_type = 0
    target_msg_type = {1: "text", 3: "image", 43: "video", 47: "emoji"}.get(ref_type)
    if not target_msg_type:
        return None

    raw_ref = str(quote_payload.get("ref_content") or quote_payload.get("ref_title") or "").strip()
    if not raw_ref:
        return None

    cutoff = now_shanghai() - timedelta(days=_QUOTE_LOOKUP_WINDOW_DAYS)
    type_filter = (
        Message.message_type.in_(("text", "quote"))
        if target_msg_type == "text"
        else Message.message_type == target_msg_type
    )
    candidates = db.scalars(
        select(Message)
        .where(
            Message.tenant_id == int(target_channel.tenant_id),
            Message.conversation_id == int(target_conversation.id),
            type_filter,
            Message.created_at >= cutoff,
        )
        .order_by(Message.id.desc())
        .limit(_QUOTE_LOOKUP_LIMIT)
    ).all()
    if not candidates:
        return None

    matched_message: Message | None = None
    if target_msg_type in {"image", "video", "emoji"}:
        ref_aeskey, ref_md5 = _extract_media_keys(
            raw_ref,
            quote_payload.get("image_info") if isinstance(quote_payload.get("image_info"), Mapping) else None,
        )
        if not ref_aeskey and not ref_md5:
            return None
        for cand in candidates:
            if cand.status in {"failed", "revoked"} or cand.external_status == "pending" or not cand.external_message_id:
                continue
            cand_aeskey, cand_md5 = _extract_media_keys(cand.content or "")
            # 微信引用图片时 mid/big 图 md5 可能不同但 aeskey 完全一致；表情和同图则 md5 精确一致。
            if (ref_aeskey and cand_aeskey and ref_aeskey == cand_aeskey) or (ref_md5 and cand_md5 and ref_md5 == cand_md5):
                matched_message = cand
                break
    else:
        normalized_ref = raw_ref.strip()
        stripped_ref = _strip_relay_prefix(normalized_ref)
        for cand in candidates:
            if cand.status in {"failed", "revoked"} or cand.external_status == "pending" or not cand.external_message_id:
                continue
            cand_text = str(cand.content or "").strip()
            if cand.message_type == "quote" and cand_text.lstrip().startswith("<"):
                nested = parse_quote_payload(cand_text) or {}
                if nested.get("title"):
                    cand_text = str(nested["title"]).strip()
            if not cand_text:
                continue
            if (
                cand_text == normalized_ref
                or (stripped_ref and cand_text == stripped_ref)
                or _strip_relay_prefix(cand_text) == normalized_ref
                or (stripped_ref and _strip_relay_prefix(cand_text) == stripped_ref)
            ):
                matched_message = cand
                break

    if matched_message is None:
        return None
    try:
        return quote_payload_for(db, target_channel, matched_message)
    except ValueError:
        return None


def _format_quote_ref_snippet(quote_payload: Mapping[str, Any]) -> str:
    """把被引用消息（文字、图片/表情/视频/语音 XML、链接/文件/嵌套引用 XML）转为可读摘要，绝不透传原始 XML。"""

    try:
        ref_type = int(quote_payload.get("ref_type") or 0)
    except (TypeError, ValueError):
        ref_type = 0
    if ref_type in REFER_LABELS:
        return REFER_LABELS[ref_type]

    raw_ref = str(quote_payload.get("ref_content") or quote_payload.get("ref_title") or "").strip()
    if not raw_ref:
        return ""

    # 微信引用卡片/文件/嵌套引用（ref_type=49）或无 ref_type 的媒体 XML 统一解析为简洁中文摘要。
    if ref_type == 49 or raw_ref.lstrip().startswith("<") or "<msg>" in raw_ref or "<appmsg" in raw_ref:
        lowered = raw_ref.lower()
        if "<img " in lowered or "<img>" in lowered:
            return "[图片]"
        if "<emoji " in lowered or "<emoji>" in lowered:
            return "[表情]"
        if "<videomsg" in lowered:
            return "[视频]"
        if "<voicemsg" in lowered:
            return "[语音]"
        view = describe_message(raw_ref)
        kind = str(view.get("kind") or "")
        if kind == "quote":
            nested_text = str(view.get("reply") or view.get("text") or view.get("title") or "").strip()
            return " ".join(nested_text.split())[:80] or "[引用消息]"
        if kind == "media":
            label = str(view.get("label") or "媒体").strip()
            title = str(view.get("title") or "").strip()
            return f"[{label}] {title}"[:80] if title else f"[{label}]"
        if kind in {"link", "article", "mini_program", "merged", "notice"}:
            tag = str(view.get("tag") or "卡片").strip()
            title = str(view.get("title") or "").strip()
            return f"[{tag}] {title}"[:80] if title else f"[{tag}]"
        plain = str(view.get("text") or "").strip()
        if plain and not plain.startswith("<"):
            return " ".join(plain.split())[:80]
        return "[消息]"

    return " ".join(raw_ref.split())[:80]


def _build_text_or_quote_content(
    room: GroupRelayRoom,
    sender_name: str,
    source_group_name: str,
    message_type: str,
    content: str,
    details: Mapping[str, Any],
) -> tuple[str, str]:
    """返回 (完整转发正文, 流水摘要)。"""

    prefix = _format_prefix(room, sender_name, source_group_name)
    if message_type == "quote" and room.relay_quote:
        quote_payload = details.get("quote_payload") if isinstance(details.get("quote_payload"), Mapping) else None
        if not quote_payload:
            quote_payload = parse_quote_payload(str(details.get("content_xml") or content or "")) or {}
        reply_body = str(quote_payload.get("title") or content or "").strip()
        ref_sender = str(
            quote_payload.get("ref_name")
            or quote_payload.get("ref_sender")
            or quote_payload.get("display_name")
            or ""
        ).strip()
        ref_snippet = _format_quote_ref_snippet(quote_payload)
        if ref_snippet:
            ref_line = f"> 引用 {ref_sender}：{ref_snippet}" if ref_sender else f"> 引用：{ref_snippet}"
            full_text = f"{prefix}\n{ref_line}\n{reply_body}"
            return full_text, f"[引用] {reply_body}"[:240]
        return f"{prefix}{reply_body}", reply_body[:240]
    cleaned = str(content or "").strip()
    return f"{prefix}{cleaned}", cleaned[:240]


def dispatch_group_relay(
    db: Session,
    channel: Channel,
    normalized_event: Mapping[str, Any],
    *,
    conversation_id: int | None,
    message_id: int | None,
    executed_features: list[str] | tuple[str, ...] = (),
    dispatch_report: Any = None,
) -> dict[str, Any] | None:
    """在主调度链末尾执行跨群聊天转发；命中指令或回显时立即跳过。"""

    conversation_payload = normalized_event.get("conversation") if isinstance(normalized_event.get("conversation"), Mapping) else None
    if not conversation_id or not isinstance(conversation_payload, Mapping):
        return None
    if str(conversation_payload.get("chat_type") or "").strip().lower() != "group":
        return None

    source_conversation = db.get(Conversation, int(conversation_id))
    if source_conversation is None or int(source_conversation.channel_id or 0) != int(channel.id):
        return None
    source_chatroom = db.scalar(
        select(Chatroom).where(
            Chatroom.tenant_id == int(channel.tenant_id),
            Chatroom.channel_id == int(channel.id),
            Chatroom.external_id == str(source_conversation.external_id),
            Chatroom.is_active.is_(True),
            Chatroom.status != "left",
        )
    )
    if source_chatroom is None:
        return None

    membership = db.scalar(
        select(GroupRelayMember).where(
            GroupRelayMember.tenant_id == int(channel.tenant_id),
            GroupRelayMember.chatroom_id == int(source_chatroom.id),
            GroupRelayMember.can_send.is_(True),
        )
    )
    if membership is None:
        return None
    room = db.get(GroupRelayRoom, int(membership.room_id))
    if room is None or not bool(room.is_enabled):
        return None

    # 1. 回显与多账号防环路守卫
    if is_relay_echo(db, channel, normalized_event, chatroom=source_chatroom):
        return {"status": "skipped", "reason": "relay_echo", "room_id": int(room.id)}

    # 2. 指令严格隔离：已命中群功能、插件、AI 或符合命令前缀/@机器人规则的消息绝不跨群
    skip_cmd, skip_reason = should_skip_as_command(
        normalized_event,
        executed_features=executed_features,
        dispatch_report=dispatch_report,
        skip_commands=bool(room.skip_commands),
    )
    if skip_cmd:
        return {"status": "skipped", "reason": skip_reason, "room_id": int(room.id)}

    msg_event = normalized_event.get("message") if isinstance(normalized_event.get("message"), Mapping) else {}
    details = normalized_event.get("details") if isinstance(normalized_event.get("details"), Mapping) else {}
    message_type = str(msg_event.get("message_type") or "text").strip().lower() or "text"
    content = str(msg_event.get("content") or "").strip()
    if message_type not in SUPPORTED_RELAY_TYPES:
        return None
    if message_type in MEDIA_TYPES | LINK_TYPES and not bool(room.relay_media):
        return {"status": "skipped", "reason": "media_disabled", "room_id": int(room.id)}
    if message_type in TEXT_TYPES and not content:
        return None

    targets = _load_target_members(db, room=room, source_chatroom_id=int(source_chatroom.id))
    if not targets:
        return {"status": "skipped", "reason": "no_targets", "room_id": int(room.id)}

    source_message = db.get(Message, int(message_id)) if message_id else None
    sender_name = _resolve_sender_name(db, source_chatroom, source_message, normalized_event)
    source_group_name = str(membership.alias or source_chatroom.remark or source_chatroom.name or source_conversation.title or "来源群").strip()

    media_info = details.get("media") if isinstance(details.get("media"), Mapping) else {}
    media_key = next(
        (str(media_info.get(k) or "").strip() for k in ("image_md5", "app_msg_url", "emoji_cdn_url", "voice_url", "image_mid_url") if media_info.get(k)),
        "",
    )
    fingerprint = build_relay_fingerprint(int(room.id), message_type, content=content, media_key=media_key)

    media_quote_payload: dict[str, Any] = {}
    if message_type in MEDIA_TYPES and bool(room.relay_quote):
        ref_svrid = _extract_media_refer_svrid(content, details, source_message)
        if ref_svrid:
            media_quote_payload = _build_media_quote_payload(
                db,
                source_chatroom=source_chatroom,
                source_conversation=source_conversation,
                ref_svrid=ref_svrid,
            )

    summary = ""
    if message_type in TEXT_TYPES:
        forward_text, summary = _build_text_or_quote_content(room, sender_name, source_group_name, message_type, content, details)
    elif message_type in LINK_TYPES:
        link_info = _extract_link_info(content, details)
        summary = f"[链接] {link_info['title'] or link_info['url'] or content}"[:240]
    elif media_quote_payload:
        summary = f"[引用回复{MEDIA_LABELS.get(message_type, message_type)}]"
    else:
        summary = f"[{MEDIA_LABELS.get(message_type, message_type)}]"

    record = GroupRelayRecord(
        tenant_id=int(channel.tenant_id),
        room_id=int(room.id),
        source_chatroom_id=int(source_chatroom.id),
        source_channel_id=int(channel.id),
        source_message_id=int(source_message.id) if source_message is not None else None,
        message_type=message_type,
        sender_name=sender_name[:128],
        summary=summary[:255],
        fingerprint=fingerprint,
        target_count=len(targets),
        queued_count=0,
        status="queued",
    )
    db.add(record)
    db.flush()

    queued_targets = 0
    pending_media_target_ids: list[int] = []

    if message_type in TEXT_TYPES:
        quote_payload: Mapping[str, Any] = {}
        if message_type == "quote" and room.relay_quote:
            raw_qp = details.get("quote_payload")
            if isinstance(raw_qp, Mapping):
                quote_payload = raw_qp
            else:
                quote_payload = parse_quote_payload(str(details.get("content_xml") or content or "")) or {}
        reply_only_text = f"{_format_prefix(room, sender_name, source_group_name)}{str(quote_payload.get('title') or content or '').strip()}"
        for _member, target_chatroom, target_channel in targets:
            target_conv = _ensure_target_conversation(db, target_channel, target_chatroom)
            outbound_item: dict[str, Any] = {"message_type": "text", "content": forward_text}
            if quote_payload:
                native_quote = _resolve_target_quote_fields(
                    db,
                    target_channel=target_channel,
                    target_conversation=target_conv,
                    quote_payload=quote_payload,
                )
                if native_quote:
                    # 在目标群精准定位到原图片/表情/视频/文字时，下发微信原生引用气泡，不再拼接纯文本引用头。
                    outbound_item = {"message_type": "text", "content": reply_only_text, **native_quote}
            _enqueue_target_payloads(
                db,
                target_channel=target_channel,
                target_conversation=target_conv,
                payloads=[outbound_item],
                record_id=int(record.id),
            )
            queued_targets += 1
    elif message_type in LINK_TYPES:
        link_info = _extract_link_info(content, details)
        for _member, target_chatroom, target_channel in targets:
            target_conv = _ensure_target_conversation(db, target_channel, target_chatroom)
            payloads = _build_link_payloads(
                room=room,
                sender_name=sender_name,
                source_group_name=source_group_name,
                source_channel=channel,
                target_channel=target_channel,
                source_message=source_message,
                link_info=link_info,
            )
            _enqueue_target_payloads(
                db,
                target_channel=target_channel,
                target_conversation=target_conv,
                payloads=payloads,
                record_id=int(record.id),
            )
            queued_targets += 1
    else:
        # 媒体类：同微桥账号优先立即走原生转发，跨账号/跨渠道或语音检查本地媒体并按需拉取
        native_targets: list[tuple[Chatroom, Channel]] = []
        transfer_targets: list[tuple[Chatroom, Channel]] = []
        for _member, target_chatroom, target_channel in targets:
            if _can_native_webridge_forward(channel, target_channel, message_type, source_message):
                native_targets.append((target_chatroom, target_channel))
            else:
                transfer_targets.append((target_chatroom, target_channel))

        for target_chatroom, target_channel in native_targets:
            target_conv = _ensure_target_conversation(db, target_channel, target_chatroom)
            header_item = _build_media_header_payload(
                db,
                room=room,
                sender_name=sender_name,
                source_group_name=source_group_name,
                message_type=message_type,
                target_channel=target_channel,
                target_conversation=target_conv,
                media_quote_payload=media_quote_payload,
            )
            _enqueue_target_payloads(
                db,
                target_channel=target_channel,
                target_conversation=target_conv,
                payloads=[
                    header_item,
                    {"message_type": "forward", "message_id": str(source_message.external_message_id)},
                ],
                record_id=int(record.id),
            )
            queued_targets += 1

        if transfer_targets:
            downloaded = _read_downloaded_attachment(db, source_message) if source_message is not None else None
            if downloaded is not None:
                media_bytes, file_name, mime_type = downloaded
                for target_chatroom, target_channel in transfer_targets:
                    target_conv = _ensure_target_conversation(db, target_channel, target_chatroom)
                    header_item = _build_media_header_payload(
                        db,
                        room=room,
                        sender_name=sender_name,
                        source_group_name=source_group_name,
                        message_type=message_type,
                        target_channel=target_channel,
                        target_conversation=target_conv,
                        media_quote_payload=media_quote_payload,
                    )
                    payloads = _build_cross_channel_media_payloads(
                        room=room,
                        sender_name=sender_name,
                        source_group_name=source_group_name,
                        message_type=message_type,
                        target_channel=target_channel,
                        media_bytes=media_bytes,
                        file_name=file_name,
                        mime_type=mime_type,
                        source_message_id=int(source_message.id) if source_message else None,
                        header_payload=header_item,
                    )
                    _enqueue_target_payloads(
                        db,
                        target_channel=target_channel,
                        target_conversation=target_conv,
                        payloads=payloads,
                        record_id=int(record.id),
                    )
                    queued_targets += 1
            elif source_message is not None and channel.channel_type in {"wechat_webridge", "wechat_ipad", "wechat_gugatool"}:
                # 触发按需拉取，并创建异步等待任务，不阻塞当前消息主链
                req_state = message_media.request(db, source_message)
                if req_state.get("state") in {"loading", "ready"}:
                    pending_media_target_ids = [int(c.id) for c, _ch in transfer_targets]
                    job_payload: dict[str, Any] = {
                        "record_id": int(record.id),
                        "room_id": int(room.id),
                        "source_message_id": int(source_message.id),
                        "sender_name": sender_name,
                        "source_group_name": source_group_name,
                        "message_type": message_type,
                        "target_chatroom_ids": pending_media_target_ids,
                    }
                    if media_quote_payload:
                        job_payload["media_quote_payload"] = dict(media_quote_payload)
                    enqueue_job(
                        db,
                        job_type=GROUP_RELAY_MEDIA_JOB,
                        payload=job_payload,
                        priority=90,
                        related_type="group_relay_record",
                        related_id=int(record.id),
                        available_at=now_shanghai() + timedelta(seconds=MEDIA_WAIT_INTERVAL_SECONDS),
                    )
                else:
                    # 源渠道无法拉取（如缺少微信消息号），立即降级为文字提示避免漏消息
                    for target_chatroom, target_channel in transfer_targets:
                        target_conv = _ensure_target_conversation(db, target_channel, target_chatroom)
                        header_item = _build_media_header_payload(
                            db,
                            room=room,
                            sender_name=sender_name,
                            source_group_name=source_group_name,
                            message_type=message_type,
                            target_channel=target_channel,
                            target_conversation=target_conv,
                            media_quote_payload=media_quote_payload,
                        )
                        header_item["content"] = f"{header_item['content']}（原渠道暂无法拉取媒体内容）"
                        _enqueue_target_payloads(
                            db,
                            target_channel=target_channel,
                            target_conversation=target_conv,
                            payloads=[header_item],
                            record_id=int(record.id),
                        )
                        queued_targets += 1
            else:
                for target_chatroom, target_channel in transfer_targets:
                    target_conv = _ensure_target_conversation(db, target_channel, target_chatroom)
                    header_item = _build_media_header_payload(
                        db,
                        room=room,
                        sender_name=sender_name,
                        source_group_name=source_group_name,
                        message_type=message_type,
                        target_channel=target_channel,
                        target_conversation=target_conv,
                        media_quote_payload=media_quote_payload,
                    )
                    header_item["content"] = f"{header_item['content']}（当前渠道暂不支持跨账号拉取该媒体）"
                    _enqueue_target_payloads(
                        db,
                        target_channel=target_channel,
                        target_conversation=target_conv,
                        payloads=[header_item],
                        record_id=int(record.id),
                    )
                    queued_targets += 1

    record.queued_count = queued_targets
    if pending_media_target_ids:
        record.status = "waiting_media"
    elif queued_targets == len(targets):
        record.status = "queued"
    elif queued_targets > 0:
        record.status = "partial"
    else:
        record.status = "failed"
    db.flush()

    logger.info(
        "group relay dispatched",
        extra={
            "room_id": int(room.id),
            "source_chatroom_id": int(source_chatroom.id),
            "message_type": message_type,
            "target_count": len(targets),
            "queued_count": queued_targets,
            "status": record.status,
        },
    )
    return {
        "status": record.status,
        "room_id": int(room.id),
        "room_name": room.name,
        "record_id": int(record.id),
        "target_count": len(targets),
        "queued_count": queued_targets,
    }


def process_group_relay_media_job(db: Session, job: TaskJob, payload: dict[str, Any]) -> dict[str, Any]:
    """异步等待跨账号/跨渠道媒体下载完成后继续转发；超时或失败时降级文字通知。"""

    record = db.get(GroupRelayRecord, int(payload.get("record_id") or 0))
    room = db.get(GroupRelayRoom, int(payload.get("room_id") or 0))
    source_message = db.get(Message, int(payload.get("source_message_id") or 0))
    if record is None or room is None or source_message is None or not bool(room.is_enabled):
        return {"status": "skipped", "reason": "relay_target_missing"}

    target_ids = [int(item) for item in payload.get("target_chatroom_ids") or [] if int(item) > 0]
    if not target_ids:
        return {"status": "skipped", "reason": "empty_targets"}

    state = message_media.status(db, source_message)
    elapsed = (now_shanghai() - ensure_shanghai_datetime(job.created_at)).total_seconds()
    if state.get("state") == "loading" and elapsed < MEDIA_WAIT_TIMEOUT_SECONDS:
        # 纯等待不消耗重试次数，释放工作线程 3 秒后再检查
        job.status = "pending"
        job.available_at = now_shanghai() + timedelta(seconds=MEDIA_WAIT_INTERVAL_SECONDS)
        job.started_at = None
        job.locked_at = None
        job.finished_at = None
        job.error_message = None
        job.attempts = max(0, int(job.attempts or 0) - 1)
        db.commit()
        return {"status": "deferred", "reason": "media_loading"}

    downloaded = _read_downloaded_attachment(db, source_message) if state.get("state") == "ready" else None
    message_type = str(payload.get("message_type") or source_message.message_type or "image")
    sender_name = str(payload.get("sender_name") or "群成员")
    source_group_name = str(payload.get("source_group_name") or "来源群")
    media_quote_payload = (
        payload.get("media_quote_payload")
        if isinstance(payload.get("media_quote_payload"), Mapping)
        else None
    )

    rows = db.execute(
        select(Chatroom, Channel)
        .join(Channel, Channel.id == Chatroom.channel_id)
        .where(
            Chatroom.tenant_id == int(room.tenant_id),
            Chatroom.id.in_(target_ids),
            Chatroom.is_active.is_(True),
            Chatroom.status != "left",
            Channel.deleted_at.is_(None),
            Channel.is_enabled.is_(True),
        )
    ).all()

    delivered = 0
    for target_chatroom, target_channel in rows:
        target_conv = _ensure_target_conversation(db, target_channel, target_chatroom)
        header_item = _build_media_header_payload(
            db,
            room=room,
            sender_name=sender_name,
            source_group_name=source_group_name,
            message_type=message_type,
            target_channel=target_channel,
            target_conversation=target_conv,
            media_quote_payload=media_quote_payload,
        )
        if downloaded is not None:
            media_bytes, file_name, mime_type = downloaded
            outbound_payloads = _build_cross_channel_media_payloads(
                room=room,
                sender_name=sender_name,
                source_group_name=source_group_name,
                message_type=message_type,
                target_channel=target_channel,
                media_bytes=media_bytes,
                file_name=file_name,
                mime_type=mime_type,
                source_message_id=int(source_message.id),
                header_payload=header_item,
            )
        else:
            header_item["content"] = f"{header_item['content']}（原媒体拉取超时或失败，已转为文字提示）"
            outbound_payloads = [header_item]
        _enqueue_target_payloads(
            db,
            target_channel=target_channel,
            target_conversation=target_conv,
            payloads=outbound_payloads,
            record_id=int(record.id),
        )
        delivered += 1

    record.queued_count = int(record.queued_count or 0) + delivered
    if downloaded is None:
        record.error_message = str(state.get("error") or "原媒体拉取超时，已降级为文字提示")[:500]
    record.status = "queued" if record.queued_count >= record.target_count else ("partial" if record.queued_count > 0 else "failed")
    db.flush()
    return {"status": record.status, "delivered": delivered, "media_ready": downloaded is not None}

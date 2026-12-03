"""微信视频号解析插件：识别 finderFeed 或 sph 短链，解析后发送卡片和可选视频。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from app.core.logging import get_logger
from app.services.plugin_runtime.contracts import PluginExecutionRequest, PluginExecutionResult
from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from app.services.plugin_runtime.replies import PluginReplyError, standard_replies, text_reply
from plugins.wechat_channel_parser.service import (
    DEFAULT_PARSE_API_URL,
    ChannelParseError,
    build_replies,
    extract_finder_ids,
    extract_sph_url,
    get_share_url_via_gugatool,
    normalize_parse_result,
    parse_share_url,
)

logger = get_logger(__name__)


@dataclass(frozen=True)
class ChannelParserConfig:
    parse_api_url: str
    parse_api_secret: str
    send_video: bool
    max_video_size_mb: int
    timeout_seconds: int


def matches_event(context) -> dict[str, object]:
    """只匹配视频号卡片、finderFeed 或现成的 sph 短链。"""

    chat_type = str(getattr(context, "chat_type", "") or "").strip().lower()
    message_type = str(getattr(context, "message_type", "") or "text").strip().lower()
    if chat_type not in {"direct", "group"}:
        return {"matched": False, "reason": "unsupported_chat_type"}

    content = str(getattr(context, "content", "") or "")
    if extract_sph_url(content):
        return {
            "matched": True,
            "reason": "wechat_channel_sph_url_hit",
            "debug": {"message_type": message_type, "source": "sph_url"},
        }

    normalized = getattr(context, "normalized_event", {}) or {}
    details = normalized.get("details") if isinstance(normalized, Mapping) else {}
    object_id, object_nonce_id = extract_finder_ids(details, content)
    channel_type = str(getattr(context, "channel_type", "") or "")
    matched = bool(object_id) and channel_type == "wechat_gugatool"
    return {
        "matched": matched,
        "reason": "wechat_channel_finder_feed_hit" if matched else "wechat_channel_finder_feed_requires_gugatool",
        "debug": {
            "message_type": message_type,
            "has_object_id": bool(object_id),
            "has_object_nonce_id": bool(object_nonce_id),
            "channel_type": channel_type,
        },
    }


def execute_action(request: PluginExecutionRequest) -> PluginExecutionResult:
    """解析视频号并生成链接卡片；视频可确认未超限时追加视频回复。"""

    config = _load_config(request.config)
    if request.action == "reload":
        return PluginExecutionResult(
            ok=True,
            status="running",
            message="微信视频号解析插件已就绪。",
            output={
                "parse_api_configured": bool(config.parse_api_url),
                "parse_api_secret_configured": bool(config.parse_api_secret),
                "send_video": config.send_video,
                "max_video_size_mb": config.max_video_size_mb,
            },
        )
    if request.action != "execute":
        return PluginExecutionResult(ok=False, status="unsupported", message=f"不支持的动作: {request.action}")

    payload = request.payload if isinstance(request.payload, Mapping) else {}
    content = _resolve_content(payload)
    normalized = payload.get("normalized_event") if isinstance(payload.get("normalized_event"), Mapping) else {}
    details = normalized.get("details") if isinstance(normalized.get("details"), Mapping) else {}

    share_url = extract_sph_url(content)
    if not share_url:
        object_id, object_nonce_id = extract_finder_ids(details, content)
        if not object_id:
            return _error("消息中没有可识别的微信视频号内容。", "share_url_required")
        context = request.context
        if context is None or str(getattr(context, "channel_type", "") or "") != "wechat_gugatool":
            return _error("当前渠道无法换取视频号分享短链。", "gugatool_required")
        try:
            share_url = get_share_url_via_gugatool(
                tenant_id=int(context.tenant_id),
                channel_id=int(context.channel_id or 0),
                object_id=object_id,
                object_nonce_id=object_nonce_id,
                timeout_seconds=min(10.0, float(config.timeout_seconds)),
            )
        except (ChannelParseError, RuntimeError, ValueError) as exc:
            logger.warning("微信视频号获取短链失败", extra={"reason": str(exc)[:300]})
            return _error("获取视频号分享短链失败，请稍后重试。", "share_url_failed")

    client = PluginHttpClient()
    try:
        raw_result = parse_share_url(
            client,
            api_url=config.parse_api_url,
            api_secret=config.parse_api_secret,
            share_url=share_url,
            timeout_seconds=config.timeout_seconds,
        )
        media = normalize_parse_result(raw_result, share_url)
        replies = build_replies(
            client,
            media,
            send_video=config.send_video,
            max_video_size_mb=config.max_video_size_mb,
            timeout_seconds=config.timeout_seconds,
        )
    except (ChannelParseError, PluginHttpError, PluginReplyError, ValueError) as exc:
        logger.warning("微信视频号解析失败", extra={"reason": str(exc)[:300]})
        return _error("微信视频号解析失败，请稍后重试。", "parse_failed")

    return PluginExecutionResult(
        ok=True,
        status="completed",
        message="已解析微信视频号。",
        output={
            "provider_status": "completed",
            "title": media.get("title") or "",
            "author": media.get("author") or "",
            "replies": standard_replies(replies),
        },
    )


def _resolve_content(payload: Mapping[str, Any]) -> str:
    for key in ("content", "message_text", "query", "url"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    normalized = payload.get("normalized_event") if isinstance(payload.get("normalized_event"), Mapping) else {}
    message = normalized.get("message") if isinstance(normalized.get("message"), Mapping) else {}
    return str(message.get("content") or "")


def _error(message: str, provider_status: str) -> PluginExecutionResult:
    return PluginExecutionResult(
        ok=False,
        status="error",
        message=message,
        output={"provider_status": provider_status, "replies": standard_replies([text_reply(message)])},
    )


def _load_config(raw_config: Mapping[str, Any]) -> ChannelParserConfig:
    raw = dict(raw_config or {})
    return ChannelParserConfig(
        parse_api_url=str(raw.get("parse_api_url") or DEFAULT_PARSE_API_URL).strip(),
        parse_api_secret=str(raw.get("parse_api_secret") or "").strip(),
        send_video=_as_bool(raw.get("send_video"), default=True),
        max_video_size_mb=_bounded_int(raw.get("max_video_size_mb"), default=80, minimum=1, maximum=500),
        timeout_seconds=_bounded_int(raw.get("timeout_seconds"), default=25, minimum=5, maximum=55),
    )


def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        normalized = default
    return max(minimum, min(normalized, maximum))


def _as_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default

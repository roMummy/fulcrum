"""多平台链接解析插件入口：识别 URL 并分发给对应平台解析器。"""

from __future__ import annotations

from typing import Any, Mapping

from app.core.logging import get_logger
from app.services.plugin_runtime.contracts import PluginExecutionRequest, PluginExecutionResult
from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from app.services.plugin_runtime.replies import PluginReplyError, standard_replies, text_reply
from plugins.link_parser.parsers import (  # noqa: F401  触发解析器注册
    acfun,
    allcpp,
    bilibili,
    instagram,
    kuaishou,
    ncm,
    nga,
    tiktok,
    twitter,
    wechat_channel,
    weibo,
    xhs,
    xiaoheihe,
    youtube,
    zhihu,
)
from plugins.link_parser.service import (
    LinkParseError,
    build_replies,
    enabled_platforms,
    find_supported_url,
    match_context_parser,
    match_parser,
    parse_url,
)
from plugins.link_parser.service import PARSER_REGISTRY

logger = get_logger(__name__)


def matches_event(context) -> dict[str, object]:
    """匹配普通 URL，或 finderFeed 这类没有显式 URL 的上下文。"""

    chat_type = str(getattr(context, "chat_type", "") or "").strip().lower()
    message_type = str(getattr(context, "message_type", "") or "text").strip().lower()
    if chat_type not in {"direct", "group"}:
        return {"matched": False, "reason": "unsupported_chat_type"}
    if message_type not in {"text", "app", "link", "video_channel"}:
        return {"matched": False, "reason": "unsupported_message_type"}

    config = getattr(context, "binding_config", None) or {}
    content = str(getattr(context, "content", "") or "")
    url = find_supported_url(content)
    spec = match_parser(url) if url else None
    if spec is not None and spec.code in enabled_platforms(config):
        return {
            "matched": True,
            "reason": "link_parser_hit",
            "debug": {"platform": spec.code, "url": url[:120]},
        }

    context_spec = match_context_parser(context, config)
    if context_spec is not None:
        return {
            "matched": True,
            "reason": "link_parser_context_hit",
            "debug": {"platform": context_spec.code, "message_type": message_type},
        }
    return {"matched": False, "reason": "unsupported_link", "debug": {"url": url[:120]}}


def execute_action(request: PluginExecutionRequest) -> PluginExecutionResult:
    config = request.config if isinstance(request.config, Mapping) else {}
    if request.action == "reload":
        return PluginExecutionResult(
            ok=True,
            status="running",
            message="多平台链接解析插件已就绪。",
            output={"platforms": sorted(spec.code for spec in PARSER_REGISTRY)},
        )
    if request.action != "execute":
        return PluginExecutionResult(ok=False, status="unsupported", message=f"不支持的动作: {request.action}")

    payload = request.payload if isinstance(request.payload, Mapping) else {}
    content = _resolve_content(payload)
    normalized = payload.get("normalized_event") if isinstance(payload.get("normalized_event"), Mapping) else {}
    runtime_context = {
        "content": content,
        "normalized_event": normalized,
        "execution": request.context,
        "payload": payload,
    }
    url = find_supported_url(content)
    spec = match_parser(url) if url else None
    if spec is None:
        spec = match_context_parser(runtime_context, config)
    if spec is None:
        return _error("消息中没有可识别的链接。", "url_required")

    client = PluginHttpClient()
    try:
        if url and spec.parse_context is None:
            result = parse_url(url, config, client)
        elif spec.parse_context is not None:
            result = spec.parse_context(runtime_context, config, client)
        else:
            result = parse_url(url, config, client)
        replies = build_replies(
            client,
            result,
            config,
            channel_type=str(getattr(request.context, "channel_type", "") or ""),
        )
    except (LinkParseError, PluginHttpError, PluginReplyError, ValueError) as exc:
        logger.warning(
            "链接解析失败",
            extra={"platform": spec.code, "reason": str(exc)[:300], "url": url[:200]},
        )
        return _error(f"{spec.display_name}解析失败，请稍后重试。", "parse_failed")

    return PluginExecutionResult(
        ok=True,
        status="completed",
        message=f"已解析{spec.display_name}链接。",
        output={
            "provider_status": "completed",
            "platform": spec.code,
            "title": result.title,
            "author": result.author,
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

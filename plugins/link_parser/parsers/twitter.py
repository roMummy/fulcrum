"""Twitter/X 解析：通过公开的 FxTwitter 接口获取推文文本与媒体直链。

完整视频/图片解析依赖外部公开接口；接口失败时只返回链接卡片，不影响消息。
"""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

DEFAULT_API_BASE = "https://api.fxtwitter.com"
TWEET_ID_RE = re.compile(r"/status(?:es)?/(\d+)", re.I)
USER_RE = re.compile(r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/([A-Za-z0-9_]+)/status", re.I)

SPEC = ParserSpec(
    code="twitter",
    display_name="Twitter/X",
    patterns=(
        re.compile(
            r"https?://(?:(?:www|mobile)\.)?twitter\.com/(?:[A-Za-z0-9_]+/)*status/\d+",
            re.I,
        ),
        re.compile(r"https?://(?:www\.)?x\.com/(?:[A-Za-z0-9_]+/)*status/\d+", re.I),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer="https://x.com/",
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    platform_config = context.get("platform_config") or {}
    timeout = _timeout(context)

    tweet_id = _tweet_id(url)
    if not tweet_id:
        raise LinkParseError("Twitter 链接缺少推文编号")
    user = _user(url)

    api_base = str(platform_config.get("api_base") or DEFAULT_API_BASE).strip().rstrip("/")
    if not api_base:
        api_base = DEFAULT_API_BASE
    api_url = f"{api_base}/status/{tweet_id}"
    headers.setdefault("Accept", "application/json, text/plain, */*")

    try:
        payload = client.get_json(
            api_url,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=2 * 1024 * 1024,
        )
    except (PluginHttpError, ValueError):
        return _fallback(url, tweet_id, user)

    tweet = payload.get("tweet") if isinstance(payload, Mapping) else None
    if not isinstance(tweet, Mapping):
        return _fallback(url, tweet_id, user)
    return _build_result(tweet, url, tweet_id, user)


def _build_result(
    tweet: Mapping[str, Any],
    url: str,
    tweet_id: str,
    user: str,
) -> LinkParseResult:
    text = str(tweet.get("text") or "").strip()
    author_data = tweet.get("author") if isinstance(tweet.get("author"), Mapping) else {}
    author = str(author_data.get("screen_name") or author_data.get("name") or user).strip()
    title = next((line.strip() for line in text.splitlines() if line.strip()), "")[:120]
    created = tweet.get("created_timestamp")

    return LinkParseResult(
        platform="twitter",
        display_name="Twitter/X",
        title=title,
        text=text[:1500],
        author=author,
        avatar_url=str(author_data.get("avatar_url") or "").strip(),
        url=url,
        timestamp=int(created) if isinstance(created, (int, float)) else None,
        media=tuple(_media_items(tweet)),
    )


def _media_items(tweet: Mapping[str, Any]) -> list[LinkMedia]:
    media = tweet.get("media")
    if not isinstance(media, Mapping):
        return []

    items: list[Mapping[str, Any]] = []
    all_items = media.get("all")
    if isinstance(all_items, list) and all_items:
        items = [item for item in all_items if isinstance(item, Mapping)]
    else:
        for key in ("videos", "animated_gifs", "photos"):
            group = media.get(key)
            if isinstance(group, list):
                items.extend(item for item in group if isinstance(item, Mapping))

    result: list[LinkMedia] = []
    for item in items:
        media_url = _clean_url(item.get("url"))
        if not media_url:
            continue
        kind = str(item.get("type") or "").strip().lower()
        is_video = kind in {"video", "gif", "animated_gif"} or ".mp4" in media_url.lower()
        if is_video:
            result.append(
                LinkMedia(
                    kind="video",
                    url=media_url,
                    cover_url=_clean_url(item.get("thumbnail_url")),
                    duration=_duration(item.get("duration")),
                )
            )
        else:
            result.append(LinkMedia(kind="image", url=media_url))
    return result


def _fallback(url: str, tweet_id: str, user: str) -> LinkParseResult:
    canonical = f"https://x.com/{user or 'i'}/status/{tweet_id}"
    return LinkParseResult(
        platform="twitter",
        display_name="Twitter/X",
        title=f"@{user} 的推文" if user else "",
        url=canonical,
    )


def _tweet_id(url: str) -> str:
    match = TWEET_ID_RE.search(url or "")
    return match.group(1) if match else ""


def _user(url: str) -> str:
    match = USER_RE.search(url or "")
    if not match:
        return ""
    user = match.group(1)
    return "" if user.lower() == "i" else user


def _clean_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    return candidate


def _duration(value: Any) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return 0.0


def _timeout(context: Mapping[str, Any]) -> float:
    config = context.get("config") or {}
    try:
        value = float(config.get("timeout_seconds") or 20)
    except (TypeError, ValueError):
        value = 20.0
    return max(3.0, min(value, 55.0))


register_parser(SPEC)

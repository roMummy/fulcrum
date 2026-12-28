"""YouTube 解析：读取 watch 页公开元数据并发送缩略图。

完整音视频下载需要 yt-dlp 等外部工具；这里只解析公开页面信息和 oEmbed 元数据，
拿不到时降级为链接卡片。
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping
from urllib.parse import parse_qs, quote, urlsplit

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{5,}$")
PLAYER_MARKER = "ytInitialPlayerResponse"

SPEC = ParserSpec(
    code="youtube",
    display_name="YouTube",
    patterns=(
        re.compile(r"https?://(?:www\.)?youtu\.be/[A-Za-z0-9_-]+", re.I),
        re.compile(
            r"https?://(?:www\.|m\.)?youtube\.com/(?:"
            r"watch\?[^ \t\r\n]*v=[A-Za-z0-9_-]+"
            r"|shorts/[A-Za-z0-9_-]+"
            r"|embed/[A-Za-z0-9_-]+"
            r"|live/[A-Za-z0-9_-]+"
            r")",
            re.I,
        ),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer="https://www.youtube.com/",
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", "https://www.youtube.com/")
    timeout = _timeout(context)

    video_id = _video_id(url)
    if not video_id:
        raise LinkParseError("YouTube 链接缺少视频编号")

    watch_url = f"https://www.youtube.com/watch?v={video_id}"
    player: Mapping[str, Any] = {}
    try:
        response = client.request(
            "GET",
            watch_url,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=6 * 1024 * 1024,
            max_redirects=3,
        )
        if response.status_code < 400:
            player = _player_response(response.text)
    except PluginHttpError:
        player = {}

    details = player.get("videoDetails") if isinstance(player.get("videoDetails"), Mapping) else {}
    if details:
        return _build_result(details, url, video_id)

    oembed = _oembed(watch_url, headers, timeout, client)
    if oembed:
        return _from_oembed(oembed, url, video_id)

    return LinkParseResult(
        platform="youtube",
        display_name="YouTube",
        title=f"YouTube 视频 {video_id}",
        url=url,
    )


def _build_result(details: Mapping[str, Any], source_url: str, video_id: str) -> LinkParseResult:
    thumb = _thumbnail(details) or f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    media: tuple[LinkMedia, ...] = ()
    if _is_http(thumb):
        media = (LinkMedia(kind="image", url=thumb, cover_url=thumb),)
    return LinkParseResult(
        platform="youtube",
        display_name="YouTube",
        title=str(details.get("title") or "").strip(),
        text=str(details.get("shortDescription") or "").strip()[:1500],
        author=str(details.get("author") or "").strip(),
        url=source_url,
        media=media,
    )


def _from_oembed(payload: Mapping[str, Any], source_url: str, video_id: str) -> LinkParseResult:
    thumb = str(payload.get("thumbnail_url") or "").strip()
    media: tuple[LinkMedia, ...] = ()
    if _is_http(thumb):
        media = (LinkMedia(kind="image", url=thumb, cover_url=thumb),)
    return LinkParseResult(
        platform="youtube",
        display_name="YouTube",
        title=str(payload.get("title") or "").strip() or f"YouTube 视频 {video_id}",
        author=str(payload.get("author_name") or "").strip(),
        url=source_url,
        media=media,
    )


def _oembed(
    watch_url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> Mapping[str, Any]:
    api_url = f"https://www.youtube.com/oembed?format=json&url={quote(watch_url, safe='')}"
    try:
        payload = client.get_json(
            api_url,
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=512 * 1024,
        )
    except (PluginHttpError, ValueError):
        return {}
    return payload if isinstance(payload, Mapping) else {}


def _thumbnail(details: Mapping[str, Any]) -> str:
    thumbnail = details.get("thumbnail")
    if not isinstance(thumbnail, Mapping):
        return ""
    candidates = thumbnail.get("thumbnails")
    if not isinstance(candidates, list):
        return ""
    best_url = ""
    best_width = -1
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        url = str(item.get("url") or "").strip()
        if not _is_http(url):
            continue
        width = item.get("width")
        width_value = int(width) if isinstance(width, (int, float)) else 0
        if width_value >= best_width:
            best_url, best_width = url, width_value
    return best_url


def _player_response(page: str) -> Mapping[str, Any]:
    index = (page or "").find(PLAYER_MARKER)
    if index < 0:
        return {}
    start = page.find("{", index)
    if start < 0:
        return {}
    payload = _balanced_json(page, start)
    return payload if isinstance(payload, Mapping) else {}


def _balanced_json(text: str, start: int) -> Any:
    depth = 0
    in_string = False
    escaped = False
    for position in range(start, len(text)):
        char = text[position]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start : position + 1])
                except (TypeError, ValueError):
                    return {}
    return {}


def _video_id(url: str) -> str:
    parsed = urlsplit(url or "")
    host = (parsed.hostname or "").lower()
    if host in {"youtu.be", "www.youtu.be"}:
        candidate = parsed.path.lstrip("/").split("/")[0]
        return candidate if VIDEO_ID_RE.match(candidate) else ""
    if host.endswith("youtube.com") or host.endswith("youtube-nocookie.com"):
        if parsed.path.startswith("/watch"):
            candidate = (parse_qs(parsed.query).get("v") or [""])[0]
            return candidate if VIDEO_ID_RE.match(candidate) else ""
        for prefix in ("/shorts/", "/embed/", "/live/", "/v/"):
            if parsed.path.startswith(prefix):
                candidate = parsed.path[len(prefix) :].split("/")[0]
                return candidate if VIDEO_ID_RE.match(candidate) else ""
    return ""


def _is_http(value: str) -> bool:
    parsed = urlsplit(value or "")
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)


def _timeout(context: Mapping[str, Any]) -> float:
    config = context.get("config") or {}
    try:
        value = float(config.get("timeout_seconds") or 20)
    except (TypeError, ValueError):
        value = 20.0
    return max(3.0, min(value, 55.0))


register_parser(SPEC)

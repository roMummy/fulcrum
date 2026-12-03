"""TikTok 解析：还原短链后读取公开页面内嵌数据；失败时只发送链接卡片。"""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any, Mapping

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import ParserSpec, register_parser

TIKTOK_REFERER = "https://www.tiktok.com/"
SHORT_LINK_RE = re.compile(r"https?://(?:vt|vm)\.tiktok\.com/|/t/", re.I)
REHYDRATION_RE = re.compile(
    r'<script[^>]+id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
    re.S | re.I,
)
SIGI_RE = re.compile(r'<script[^>]+id=["\']SIGI_STATE["\'][^>]*>(.*?)</script>', re.S | re.I)
OG_TITLE_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:title["\'][^>]*content=["\']([^"\']*)["\']',
    re.I,
)
OG_TITLE_REV_RE = re.compile(
    r'<meta[^>]+content=["\']([^"\']*)["\'][^>]*(?:property|name)=["\']og:title["\']',
    re.I,
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", TIKTOK_REFERER)
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    target = url
    if SHORT_LINK_RE.search(url or ""):
        try:
            target = client.request(
                "GET",
                url,
                headers=headers,
                total_timeout_seconds=timeout,
                max_response_bytes=2 * 1024 * 1024,
                max_redirects=5,
            ).url
        except PluginHttpError:
            return _fallback(url)

    try:
        response = client.request(
            "GET",
            target,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=8 * 1024 * 1024,
            max_redirects=3,
        )
    except PluginHttpError:
        return _fallback(url)
    if response.status_code >= 400:
        return _fallback(url)

    page = response.text
    item = _extract_item(page)
    if not item:
        return _fallback(url, _og_title(page))
    return _build(item, url)


def _build(item: Mapping[str, Any], source_url: str) -> LinkParseResult:
    author_node = item.get("author") if isinstance(item.get("author"), Mapping) else {}
    author = str(author_node.get("nickname") or author_node.get("uniqueId") or "").strip()
    avatar = _first_str(
        author_node.get("avatarMedium"),
        author_node.get("avatarThumb"),
        author_node.get("avatarLarger"),
    )
    title = str(item.get("desc") or item.get("title") or "").strip()

    video = item.get("video") if isinstance(item.get("video"), Mapping) else {}
    cover = _first_str(video.get("cover"), video.get("originCover"), video.get("dynamicCover"))
    duration = _seconds(video.get("duration"))
    play_url = _play_url(video)
    images = _image_post(item)

    media: list[LinkMedia] = []
    if images:
        media.extend(
            LinkMedia(kind="image", url=image, headers={"Referer": TIKTOK_REFERER})
            for image in images
        )
    elif play_url:
        media.append(
            LinkMedia(
                kind="video",
                url=play_url,
                cover_url=cover,
                duration=duration,
                headers={"Referer": TIKTOK_REFERER},
            )
        )

    timestamp = item.get("createTime")
    return LinkParseResult(
        platform="tiktok",
        display_name="TikTok",
        title=title or "TikTok 视频",
        text=title,
        author=author,
        avatar_url=avatar,
        url=source_url,
        timestamp=int(timestamp) if isinstance(timestamp, (int, float)) else None,
        media=tuple(media),
    )


def _extract_item(page: str) -> Mapping[str, Any]:
    for pattern in (REHYDRATION_RE, SIGI_RE):
        match = pattern.search(page or "")
        if not match:
            continue
        try:
            data = json.loads(match.group(1).strip())
        except (TypeError, ValueError):
            continue
        item = _find_item(data)
        if item:
            return item
    return {}


def _find_item(data: Any) -> Mapping[str, Any]:
    if isinstance(data, Mapping):
        scope = data.get("__DEFAULT_SCOPE__")
        if isinstance(scope, Mapping):
            detail = scope.get("webapp.video-detail")
            if isinstance(detail, Mapping):
                item_info = detail.get("itemInfo")
                item = item_info.get("itemStruct") if isinstance(item_info, Mapping) else None
                if isinstance(item, Mapping) and item:
                    return item
        module = data.get("ItemModule")
        if isinstance(module, Mapping):
            for item in module.values():
                if isinstance(item, Mapping) and _looks_like_item(item):
                    return item

    stack: list[Any] = [data]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            if _looks_like_item(current):
                return current
            stack.extend(value for value in current.values() if isinstance(value, (Mapping, list)))
        elif isinstance(current, list):
            stack.extend(value for value in current if isinstance(value, (Mapping, list)))
    return {}


def _looks_like_item(value: Mapping[str, Any]) -> bool:
    return "author" in value and ("video" in value or "imagePost" in value or "image_post_info" in value)


def _play_url(video: Mapping[str, Any]) -> str:
    for key in ("playAddr", "play_addr", "downloadAddr", "download_addr"):
        value = video.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, Mapping):
            urls = value.get("urlList") or value.get("url_list")
            if isinstance(urls, list) and urls:
                return str(urls[0]).strip()
    return ""


def _image_post(item: Mapping[str, Any]) -> list[str]:
    post = item.get("imagePost") or item.get("image_post_info")
    if not isinstance(post, Mapping):
        return []
    images = post.get("images")
    if not isinstance(images, list):
        return []
    result: list[str] = []
    for image in images:
        url = _image_url(image)
        if url:
            result.append(url)
    return result


def _image_url(image: Any) -> str:
    if isinstance(image, str):
        return image.strip() if image.strip().startswith("http") else ""
    if not isinstance(image, Mapping):
        return ""
    for key in ("imageURL", "image_url"):
        value = image.get(key)
        if isinstance(value, Mapping):
            urls = value.get("urlList") or value.get("url_list")
            if isinstance(urls, list) and urls:
                return str(urls[0]).strip()
        elif isinstance(value, str) and value.strip():
            return value.strip()
    for key in ("url", "src"):
        value = image.get(key)
        if isinstance(value, str) and value.strip().startswith("http"):
            return value.strip()
    return ""


def _fallback(url: str, title: str = "") -> LinkParseResult:
    return LinkParseResult(
        platform="tiktok",
        display_name="TikTok",
        title=title or "TikTok 视频",
        url=url,
    )


def _og_title(page: str) -> str:
    for pattern in (OG_TITLE_RE, OG_TITLE_REV_RE):
        match = pattern.search(page or "")
        if match:
            return html_lib.unescape(match.group(1)).strip()
    return ""


def _first_str(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _seconds(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


SPEC = ParserSpec(
    code="tiktok",
    display_name="TikTok",
    patterns=(
        re.compile(r"https?://(?:www\.|vt\.|vm\.|m\.)?tiktok\.com/", re.I),
    ),
    parse=parse,
    referer=TIKTOK_REFERER,
)

register_parser(SPEC)

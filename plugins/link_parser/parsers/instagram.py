"""Instagram 解析：读取公开 embed 页的图片/视频直链与文案。

完整图集解析依赖 gallery-dl 或已登录 Cookie；这里只解析公开 embed 页，
拿不到媒体时降级为链接卡片。
"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

SHORTCODE_RE = re.compile(r"/(?:p|reel|reels|tv)/([A-Za-z0-9_-]+)", re.I)
INSTAGRAM_REFERER = "https://www.instagram.com/"

CAPTION_JSON_RE = re.compile(
    r'"edge_media_to_caption"\s*:\s*\{\s*"edges"\s*:\s*\[\s*\{\s*"node"\s*:\s*\{\s*"text"\s*:\s*"((?:[^"\\]|\\.)*)"',
    re.S,
)
CAPTION_ALT_RE = re.compile(r'"caption"\s*:\s*"((?:[^"\\]|\\.)*)"')
CAPTION_HTML_RE = re.compile(r'<div class="Caption"[^>]*>(.*?)</div>', re.S)
USERNAME_JSON_RE = re.compile(r'"username"\s*:\s*"((?:[^"\\]|\\.)*)"')
USERNAME_HTML_RE = re.compile(r'class="UsernameText"[^>]*>([^<]+)<')
IMAGE_JSON_RE = re.compile(r'"display_url"\s*:\s*"((?:[^"\\]|\\.)*)"')
IMAGE_HTML_RE = re.compile(r'class="EmbeddedMediaImage"[^>]*\bsrc="([^"]+)"', re.S)
VIDEO_JSON_RE = re.compile(r'"video_url"\s*:\s*"((?:[^"\\]|\\.)*)"')
VIDEO_HTML_RE = re.compile(r"<video[^>]+src=\"([^\"]+)\"", re.S)
TAG_RE = re.compile(r"<[^>]+>")

SPEC = ParserSpec(
    code="instagram",
    display_name="Instagram",
    patterns=(
        re.compile(r"https?://(?:www\.)?instagram\.com/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+", re.I),
        re.compile(r"https?://(?:www\.)?instagr\.am/(?:p|reel|reels|tv)/[A-Za-z0-9_-]+", re.I),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer=INSTAGRAM_REFERER,
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", INSTAGRAM_REFERER)
    timeout = _timeout(context)

    match = SHORTCODE_RE.search(url or "")
    if not match:
        raise LinkParseError("Instagram 链接缺少帖子编号")
    shortcode = match.group(1)
    kind = _kind(url)

    embed_url = f"https://www.instagram.com/{kind}/{shortcode}/embed/captioned/"
    try:
        response = client.request(
            "GET",
            embed_url,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
            max_redirects=3,
        )
    except PluginHttpError:
        return _fallback(url, shortcode)
    if response.status_code >= 400:
        return _fallback(url, shortcode)
    return _parse_embed(response.text, url, shortcode)


def _parse_embed(page: str, source_url: str, shortcode: str) -> LinkParseResult:
    caption = _caption(page)
    username = _text(_first(page, USERNAME_JSON_RE) or _first(page, USERNAME_HTML_RE))
    video_url = _url(_first(page, VIDEO_JSON_RE) or _first(page, VIDEO_HTML_RE))
    image_url = _url(_first(page, IMAGE_JSON_RE) or _first(page, IMAGE_HTML_RE))

    media: list[LinkMedia] = []
    if video_url:
        media.append(
            LinkMedia(
                kind="video",
                url=video_url,
                cover_url=image_url,
                headers={"Referer": INSTAGRAM_REFERER},
            )
        )
    elif image_url:
        media.append(
            LinkMedia(kind="image", url=image_url, headers={"Referer": INSTAGRAM_REFERER})
        )

    title = next((line.strip() for line in caption.splitlines() if line.strip()), "")[:120]
    if not title:
        title = f"Instagram 帖子 {shortcode}"
    return LinkParseResult(
        platform="instagram",
        display_name="Instagram",
        title=title,
        text=caption[:1500],
        author=username,
        url=source_url,
        media=tuple(media),
    )


def _fallback(url: str, shortcode: str) -> LinkParseResult:
    return LinkParseResult(
        platform="instagram",
        display_name="Instagram",
        title=f"Instagram 帖子 {shortcode}",
        url=url,
    )


def _caption(page: str) -> str:
    raw = _first(page, CAPTION_JSON_RE) or _first(page, CAPTION_ALT_RE)
    if raw:
        return html.unescape(_decode(raw)).strip()
    match = CAPTION_HTML_RE.search(page or "")
    if not match:
        return ""
    text = html.unescape(TAG_RE.sub("\n", match.group(1)))
    return "\n".join(part.strip() for part in text.splitlines() if part.strip())


def _first(page: str, pattern: re.Pattern[str]) -> str:
    match = pattern.search(page or "")
    return match.group(1) if match else ""


def _decode(raw: str) -> str:
    try:
        return str(json.loads(f'"{raw}"'))
    except (TypeError, ValueError):
        return html.unescape(raw)


def _text(raw: str) -> str:
    return html.unescape(_decode(raw)).strip() if raw else ""


def _url(raw: str) -> str:
    candidate = _decode(raw).strip() if raw else ""
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    return candidate


def _kind(url: str) -> str:
    match = re.search(r"/(p|reel|reels|tv)/", url or "", re.I)
    if not match:
        return "p"
    kind = match.group(1).lower()
    return "reels" if kind == "reels" else kind


def _timeout(context: Mapping[str, Any]) -> float:
    config = context.get("config") or {}
    try:
        value = float(config.get("timeout_seconds") or 20)
    except (TypeError, ValueError):
        value = 20.0
    return max(3.0, min(value, 55.0))


register_parser(SPEC)

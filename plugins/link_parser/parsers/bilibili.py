"""B 站解析：视频、专栏 cv、Opus（失败时降级为链接卡片）。"""

from __future__ import annotations

import html
import json
import re
import time
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
AVID_RE = re.compile(r"/video/av(\d+)", re.I)
READ_RE = re.compile(r"/read/cv(\d+)", re.I)
OPUS_RE = re.compile(r"/opus/(\d+)", re.I)
TAG_RE = re.compile(r"<[^>]+>")

PCDN_HOSTS = (
    "mcdn.bilivideo.com",
    "mcdn.bilivideo.cn",
    "szbdyd.com",
    "mountaintoys.cn",
    "nexusedgeio.com",
    "ahdohpiechei.com",
)

SPEC = ParserSpec(
    code="bilibili",
    display_name="B站",
    patterns=(
        re.compile(r"https?://b23\.tv/", re.I),
        re.compile(r"https?://(?:www\.)?bilibili\.com/video/", re.I),
        re.compile(r"https?://(?:www\.)?bilibili\.com/read/cv\d+", re.I),
        re.compile(r"https?://(?:www\.)?bilibili\.com/opus/\d+", re.I),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer="https://www.bilibili.com/",
)


_BUVID_CACHE: tuple[str, float] = ("", 0.0)


def _ensure_buvid(
    client: PluginHttpClient,
    headers: Mapping[str, str],
    timeout: float,
) -> dict[str, str]:
    """匿名获取 buvid3/buvid4；服务器 IP 首次请求 B 站接口常被 412，需要这组 Cookie。"""

    global _BUVID_CACHE
    current = dict(headers)
    existing_cookie = str(current.get("Cookie") or "").strip()
    if "buvid3=" in existing_cookie:
        return current

    cached_cookie, expires_at = _BUVID_CACHE
    if cached_cookie and expires_at > time.monotonic():
        current["Cookie"] = f"{existing_cookie}; {cached_cookie}".strip("; ")
        return current

    try:
        payload = client.get_json(
            "https://api.bilibili.com/x/frontend/finger/spi",
            headers=dict(headers),
            total_timeout_seconds=min(10.0, max(3.0, timeout)),
            max_response_bytes=512 * 1024,
        )
    except (PluginHttpError, ValueError):
        return current
    data = payload.get("data") if isinstance(payload, Mapping) else {}
    buvid3 = str((data or {}).get("b_3") or "").strip()
    buvid4 = str((data or {}).get("b_4") or "").strip()
    if not buvid3:
        return current
    cookie_value = f"buvid3={buvid3}" + (f"; buvid4={buvid4}" if buvid4 else "")
    _BUVID_CACHE = (cookie_value, time.monotonic() + 1800)
    current["Cookie"] = f"{existing_cookie}; {cookie_value}".strip("; ")
    return current


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", "https://www.bilibili.com/")
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    target = url
    if "b23.tv" in url:
        try:
            target = client.request(
                "GET",
                url,
                headers=headers,
                total_timeout_seconds=timeout,
                max_response_bytes=4 * 1024 * 1024,
                max_redirects=5,
            ).url
        except PluginHttpError as exc:
            raise LinkParseError("B站短链展开失败") from exc

    headers = _ensure_buvid(client, headers, timeout)
    quality = _quality(context.get("config", {}).get("bilibili_quality"))

    if match := READ_RE.search(target):
        return _parse_article(match.group(1), url, headers, timeout, client)
    if match := OPUS_RE.search(target):
        return _parse_opus(match.group(1), url, headers, timeout, client)

    bvid_match = BVID_RE.search(target)
    avid_match = AVID_RE.search(target)
    if bvid_match:
        return _parse_video(bvid=bvid_match.group(1), avid=None, url=url, headers=headers, timeout=timeout, client=client, quality=quality)
    if avid_match:
        return _parse_video(bvid=None, avid=avid_match.group(1), url=url, headers=headers, timeout=timeout, client=client, quality=quality)
    raise LinkParseError("B站链接缺少视频编号")


def _quality(value: Any) -> int:
    try:
        quality = int(value)
    except (TypeError, ValueError):
        quality = 32
    return quality if quality in {16, 32, 64, 80} else 32


def _parse_video(
    *,
    bvid: str | None,
    avid: str | None,
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
    quality: int,
) -> LinkParseResult:
    query = f"bvid={bvid}" if bvid else f"aid={avid}"
    try:
        payload = client.get_json(
            f"https://api.bilibili.com/x/web-interface/view?{query}",
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
        )
    except (PluginHttpError, ValueError) as exc:
        raise LinkParseError("B站视频信息获取失败") from exc
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping):
        raise LinkParseError("B站视频不存在或接口受限")

    page_num = _page_number(url)
    pages = data.get("pages") if isinstance(data.get("pages"), list) else []
    page = _select_page(pages, page_num)
    cid = page.get("cid") if isinstance(page, Mapping) else None
    data_title = str(data.get("title") or "").strip()
    page_part = str((page.get("part") if isinstance(page, Mapping) else "") or "").strip()
    # 单 P 视频用作品标题；多 P 才拼接分 P 名，避免把文件名当成标题。
    title = f"{data_title} - {page_part}" if len(pages) > 1 and page_part else (data_title or page_part)
    owner = data.get("owner") if isinstance(data.get("owner"), Mapping) else {}
    author = str(owner.get("name") or "").strip()
    cover = str(data.get("pic") or "").strip()
    duration = _duration(page.get("duration") if isinstance(page, Mapping) else data.get("duration"))
    timestamp = data.get("pubdate")
    media: list[LinkMedia] = []
    if cid:
        video_url = _play_url(str(data.get("bvid") or bvid or ""), str(cid), headers, timeout, client, quality)
        if video_url:
            media_headers = {"Referer": "https://www.bilibili.com/"}
            if headers.get("Cookie"):
                media_headers["Cookie"] = str(headers["Cookie"])
            media.append(
                LinkMedia(
                    kind="video",
                    url=video_url,
                    cover_url=cover,
                    duration=duration,
                    title=title,
                    headers=media_headers,
                )
            )
    return LinkParseResult(
        platform="bilibili",
        display_name="B站",
        title=title,
        text=str(data.get("desc") or "").strip(),
        author=author,
        avatar_url=str(owner.get("face") or "").strip(),
        url=url,
        timestamp=int(timestamp) if isinstance(timestamp, (int, float)) else None,
        media=tuple(media),
    )


def _parse_article(
    read_id: str,
    source_url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    try:
        payload = client.get_json(
            f"https://api.bilibili.com/x/article/view?id={read_id}",
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=8 * 1024 * 1024,
        )
    except (PluginHttpError, ValueError) as exc:
        raise LinkParseError("B站专栏信息获取失败") from exc
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping):
        raise LinkParseError("B站专栏不存在或接口受限")
    content_html = str(data.get("content") or "")
    text = html.unescape(TAG_RE.sub("\n", content_html))
    text = "\n".join(part.strip() for part in text.splitlines() if part.strip())
    images = _article_images(data, content_html)
    media = tuple(
        LinkMedia(kind="image", url=image, headers={"Referer": "https://www.bilibili.com/"})
        for image in images
    )
    author = str(
        data.get("author_name")
        or (data.get("author") or {}).get("name")
        or ""
    ).strip() if isinstance(data.get("author"), Mapping) else str(data.get("author_name") or "").strip()
    return LinkParseResult(
        platform="bilibili",
        display_name="B站专栏",
        title=str(data.get("title") or "").strip(),
        text=text[:1500],
        author=author,
        url=source_url,
        timestamp=int(data["publish_time"]) if isinstance(data.get("publish_time"), (int, float)) else None,
        media=media,
    )


def _parse_opus(
    opus_id: str,
    source_url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    """Opus 公开接口不稳定；失败时只返回链接卡片，不影响其他消息。"""

    try:
        payload = client.get_json(
            f"https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/detail?opus_id={opus_id}",
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
        )
    except (PluginHttpError, ValueError):
        payload = {}
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping):
        return LinkParseResult(
            platform="bilibili",
            display_name="B站 Opus",
            title=f"B站动态 {opus_id}",
            url=source_url,
        )
    item = data.get("item") if isinstance(data.get("item"), Mapping) else data
    title = str(item.get("title") or "").strip()
    return LinkParseResult(
        platform="bilibili",
        display_name="B站 Opus",
        title=title or f"B站动态 {opus_id}",
        text=str(item.get("description") or item.get("content") or "").strip()[:1500],
        url=source_url,
    )


def _play_url(
    bvid: str,
    cid: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
    quality: int,
) -> str:
    if not bvid:
        return ""
    try:
        payload = client.get_json(
            "https://api.bilibili.com/x/player/playurl"
            f"?bvid={bvid}&cid={cid}&qn={quality}&fnval=0&fnver=0&fourk=0",
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
        )
    except (PluginHttpError, ValueError):
        return ""
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping):
        return ""
    durl = data.get("durl")
    if isinstance(durl, list):
        for item in durl:
            if isinstance(item, Mapping) and item.get("url"):
                return str(item["url"])
    dash = data.get("dash")
    if isinstance(dash, Mapping):
        videos = dash.get("video")
        if isinstance(videos, list) and videos and isinstance(videos[0], Mapping):
            for key in ("baseUrl", "base_url"):
                if videos[0].get(key):
                    return str(videos[0][key])
    return ""


def _select_page(pages: list[Any], page_num: int) -> Mapping[str, Any]:
    if not pages:
        return {}
    index = max(0, min(page_num - 1, len(pages) - 1))
    page = pages[index]
    return page if isinstance(page, Mapping) else {}


def _page_number(url: str) -> int:
    query = parse_qs(urlsplit(url).query)
    try:
        return max(1, int((query.get("p") or ["1"])[0]))
    except (TypeError, ValueError):
        return 1


def _duration(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _article_images(data: Mapping[str, Any], content_html: str) -> list[str]:
    images: list[str] = []
    raw_images = data.get("image_urls") or data.get("images")
    if isinstance(raw_images, list):
        for item in raw_images:
            if isinstance(item, str) and item.startswith(("http://", "https://")):
                images.append(item)
    for match in re.finditer(r'<img[^>]+src=["\'](https?://[^"\']+)', content_html, re.I):
        images.append(html.unescape(match.group(1)))
    return list(dict.fromkeys(images))


register_parser(SPEC)

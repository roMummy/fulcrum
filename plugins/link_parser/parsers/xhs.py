"""小红书解析：短链、explore 页面和 discovery 页面。"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

XHS_DOMAIN = "https://www.xiaohongshu.com"
INITIAL_STATE_RE = re.compile(r"window\.__INITIAL_STATE__=(.*?)</script>", re.S)
XHS_ID_RE = re.compile(r"/(?:explore|discovery/item)/([0-9a-zA-Z]+)")
SHORT_LINK_RE = re.compile(r"https?://xhslink\.(?:com|cn)/", re.I)

SPEC = ParserSpec(
    code="xhs",
    display_name="小红书",
    patterns=(
        re.compile(r"https?://xhslink\.(?:com|cn)/", re.I),
        re.compile(r"https?://(?:www\.)?xiaohongshu\.com/(?:explore|discovery/item)/", re.I),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer="https://www.xiaohongshu.com/",
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.update(
        {
            "Origin": "https://www.xiaohongshu.com",
            "X-Requested-With": "XMLHttpRequest",
        }
    )
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)
    target = url
    if SHORT_LINK_RE.match(url):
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
            raise LinkParseError("小红书短链展开失败") from exc

    xhs_id = _xhs_id(target)
    if not xhs_id:
        raise LinkParseError("小红书链接缺少笔记编号")

    explore_url = _to_explore_url(target)
    try:
        return _parse_explore(explore_url, xhs_id, url, headers, timeout, client)
    except (LinkParseError, PluginHttpError, ValueError):
        discovery_url = _to_discovery_url(target)
        if discovery_url != explore_url:
            return _parse_discovery(discovery_url, url, headers, timeout, client)
        raise


def _parse_explore(
    url: str,
    xhs_id: str,
    source_url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    response = client.request(
        "GET",
        url,
        headers=dict(headers),
        total_timeout_seconds=timeout,
        max_response_bytes=8 * 1024 * 1024,
        max_redirects=3,
    )
    if response.status_code >= 400:
        raise LinkParseError(f"小红书页面 HTTP {response.status_code}")
    state = _initial_state(response.text)
    note = (
        state.get("note", {})
        .get("noteDetailMap", {})
        .get(xhs_id, {})
        .get("note", {})
    )
    if not isinstance(note, dict) or not note:
        raise LinkParseError("小红书笔记不存在或已删除")
    return _build_result(note, source_url, explore=True)


def _parse_discovery(
    url: str,
    source_url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    response = client.request(
        "GET",
        url,
        headers=dict(headers),
        total_timeout_seconds=timeout,
        max_response_bytes=8 * 1024 * 1024,
        max_redirects=3,
    )
    if response.status_code >= 400:
        raise LinkParseError(f"小红书页面 HTTP {response.status_code}")
    state = _initial_state(response.text)
    note_data = state.get("noteData")
    if not isinstance(note_data, dict):
        raise LinkParseError("小红书页面缺少笔记数据")
    note = (
        note_data.get("data", {}).get("noteData")
        if isinstance(note_data.get("data"), dict)
        else None
    )
    if not isinstance(note, dict):
        note = note_data
    return _build_result(note, source_url, explore=False)


def _build_result(note: Mapping[str, Any], source_url: str, *, explore: bool) -> LinkParseResult:
    title = str(note.get("title") or "").strip()
    text = str(note.get("desc") or note.get("description") or "").strip()
    user = note.get("user") if isinstance(note.get("user"), Mapping) else {}
    author = str(user.get("nickname") or user.get("nickName") or "").strip()
    avatar = str(user.get("avatar") or "").strip()

    image_urls: list[str] = []
    images = note.get("imageList") if isinstance(note.get("imageList"), list) else []
    for item in images:
        if not isinstance(item, Mapping):
            continue
        candidate = str(item.get("urlDefault") or item.get("url") or "").strip()
        if candidate:
            image_urls.append(candidate)

    video_url = _video_url(note)
    media: list[LinkMedia] = []
    if video_url:
        media.append(
            LinkMedia(
                kind="video",
                url=video_url,
                cover_url=image_urls[0] if image_urls else "",
                headers={"Referer": "https://www.xiaohongshu.com/"},
            )
        )
    else:
        media.extend(
            LinkMedia(kind="image", url=image, headers={"Referer": "https://www.xiaohongshu.com/"})
            for image in image_urls
        )

    timestamp = note.get("time") or note.get("lastUpdateTime")
    return LinkParseResult(
        platform="xhs",
        display_name="小红书",
        title=title,
        text=text,
        author=author,
        avatar_url=avatar,
        url=source_url,
        timestamp=int(timestamp / 1000) if isinstance(timestamp, (int, float)) and timestamp > 10_000_000_000 else (int(timestamp) if isinstance(timestamp, (int, float)) else None),
        media=tuple(media),
    )


def _video_url(note: Mapping[str, Any]) -> str:
    video = note.get("video")
    if not isinstance(video, Mapping):
        return ""
    media = video.get("media") if isinstance(video.get("media"), Mapping) else {}
    stream = media.get("stream") if isinstance(media.get("stream"), Mapping) else {}
    for key in ("h265", "h264", "av1", "h266"):
        candidates = stream.get(key)
        if isinstance(candidates, list) and candidates and isinstance(candidates[0], Mapping):
            url = str(candidates[0].get("masterUrl") or "").strip()
            if url:
                return url
    return ""


def _initial_state(page: str) -> dict[str, Any]:
    match = INITIAL_STATE_RE.search(page or "")
    if not match:
        raise LinkParseError("小红书分享内容已失效")
    raw = match.group(1).replace("undefined", "null")
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise LinkParseError("小红书页面数据格式无效")
    return payload


def _xhs_id(url: str) -> str:
    match = XHS_ID_RE.search(url or "")
    return match.group(1) if match else ""


def _to_explore_url(url: str) -> str:
    if "/explore/" in url:
        return url
    query = url.split("?", 1)[1] if "?" in url else ""
    xhs_id = _xhs_id(url)
    return f"{XHS_DOMAIN}/explore/{xhs_id}" + (f"?{query}" if query else "")


def _to_discovery_url(url: str) -> str:
    if "/discovery/item/" in url:
        return url
    query = url.split("?", 1)[1] if "?" in url else ""
    xhs_id = _xhs_id(url)
    return f"{XHS_DOMAIN}/discovery/item/{xhs_id}" + (f"?{query}" if query else "")


register_parser(SPEC)

"""快手解析：短链、标准链接和 chenzhongtech 分享页。"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

INIT_STATE_RE = re.compile(r"window\.INIT_STATE\s*=\s*(.*?)</script>", re.S)

SPEC = ParserSpec(
    code="kuaishou",
    display_name="快手",
    patterns=(
        re.compile(r"https?://v\.kuaishou\.com/", re.I),
        re.compile(r"https?://(?:www\.)?kuaishou\.com/", re.I),
        re.compile(r"https?://(?:v\.m\.)?chenzhongtech\.com/fw/", re.I),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer="https://v.kuaishou.com/",
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", "https://v.kuaishou.com/")
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    target = url
    if "v.kuaishou.com" in url or "chenzhongtech.com" in url:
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
            raise LinkParseError("快手短链展开失败") from exc
    target = target.replace("/fw/long-video/", "/fw/photo/")

    try:
        response = client.request(
            "GET",
            target,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=8 * 1024 * 1024,
            max_redirects=3,
        )
    except PluginHttpError as exc:
        raise LinkParseError("快手页面请求失败") from exc
    if response.status_code >= 400:
        raise LinkParseError(f"快手页面 HTTP {response.status_code}")

    match = INIT_STATE_RE.search(response.text)
    if not match:
        raise LinkParseError("快手页面缺少作品数据")
    try:
        payload = json.loads(match.group(1).strip())
    except (TypeError, ValueError) as exc:
        raise LinkParseError("快手作品数据格式无效") from exc
    if not isinstance(payload, dict):
        raise LinkParseError("快手作品数据格式无效")

    photo: Mapping[str, Any] | None = None
    for item in payload.values():
        if isinstance(item, Mapping) and isinstance(item.get("photo"), Mapping):
            photo = item["photo"]
            break
    if not photo:
        raise LinkParseError("快手页面没有视频或图集")

    author = str(photo.get("userName") or photo.get("user_name") or "未知用户").replace("\u3164", "").strip()
    media: list[LinkMedia] = []
    video_url = _first_url(photo.get("mainMvUrls"))
    if video_url:
        media.append(
            LinkMedia(
                kind="video",
                url=video_url,
                cover_url=_first_url(photo.get("coverUrls")),
                duration=_seconds(photo.get("duration")),
                headers={"Referer": "https://v.kuaishou.com/"},
            )
        )
    else:
        media.extend(
            LinkMedia(kind="image", url=image, headers={"Referer": "https://v.kuaishou.com/"})
            for image in _atlas_images(photo)
        )

    timestamp = photo.get("timestamp")
    return LinkParseResult(
        platform="kuaishou",
        display_name="快手",
        title=str(photo.get("caption") or "").strip(),
        text=str(photo.get("caption") or "").strip(),
        author=author,
        avatar_url=str(_first_url(photo.get("headUrl")) if isinstance(photo.get("headUrl"), str) else ""),
        url=url,
        timestamp=int(timestamp / 1000) if isinstance(timestamp, (int, float)) and timestamp > 10_000_000_000 else (int(timestamp) if isinstance(timestamp, (int, float)) else None),
        media=tuple(media),
    )


def _first_url(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        for item in value:
            if isinstance(item, Mapping):
                candidate = str(item.get("url") or "").strip()
                if candidate:
                    return candidate
            elif isinstance(item, str) and item.strip():
                return item.strip()
    return ""


def _seconds(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number / 1000 if number > 1000 else number


def _atlas_images(photo: Mapping[str, Any]) -> list[str]:
    ext = photo.get("ext_params") or photo.get("extParams")
    if not isinstance(ext, Mapping):
        return []
    atlas = ext.get("atlas")
    if not isinstance(atlas, Mapping):
        return []
    paths = atlas.get("list")
    cdn_list = atlas.get("cdnList") or atlas.get("cdn_list")
    if not isinstance(paths, list) or not isinstance(cdn_list, list) or not cdn_list:
        return []
    cdn = ""
    for item in cdn_list:
        if isinstance(item, Mapping) and item.get("cdn"):
            cdn = str(item["cdn"]).strip()
            break
    if not cdn:
        return []
    return [f"https://{cdn}/{str(path).lstrip('/')}" for path in paths if isinstance(path, str)]


register_parser(SPEC)

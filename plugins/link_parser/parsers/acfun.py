"""AcFun 解析：取公开视频信息；m3u8 不能直接作为播放地址，仅发送封面与链接卡片。"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Mapping

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

ACFUN_REFERER = "https://www.acfun.cn/"
ACID_RE = re.compile(r"(?:ac=|/ac)(\d+)", re.I)
VIDEO_INFO_RE = re.compile(r"window\.videoInfo\s*=(.*?)</script>", re.S)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", ACFUN_REFERER)
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    acid = _acid(url)
    if not acid:
        raise LinkParseError("AcFun 链接缺少视频编号")

    info_url = f"https://www.acfun.cn/v/ac{acid}?quickViewId=videoInfo_new&ajaxpipe=1"
    try:
        response = client.request(
            "GET",
            info_url,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=8 * 1024 * 1024,
            max_redirects=3,
        )
    except PluginHttpError as exc:
        raise LinkParseError("AcFun 页面请求失败") from exc
    if response.status_code >= 400:
        raise LinkParseError(f"AcFun 页面 HTTP {response.status_code}")

    info = _video_info(response.text)
    if not info:
        raise LinkParseError("AcFun 视频信息解析失败")

    user = info.get("user") if isinstance(info.get("user"), Mapping) else {}
    cover = _first_str(info.get("coverUrl"), info.get("cover"), info.get("pic"))
    media: list[LinkMedia] = []
    if cover:
        media.append(LinkMedia(kind="image", url=cover, headers={"Referer": ACFUN_REFERER}))

    return LinkParseResult(
        platform="acfun",
        display_name="AcFun",
        title=str(info.get("title") or "").strip(),
        text=str(info.get("description") or "").strip(),
        author=str(user.get("name") or "").strip(),
        avatar_url=str(user.get("avatar") or "").strip(),
        url=url,
        timestamp=_timestamp(info.get("createTime")),
        media=tuple(media),
    )


def _acid(url: str) -> str:
    match = ACID_RE.search(url or "")
    return match.group(1) if match else ""


def _video_info(page: str) -> dict[str, Any]:
    match = VIDEO_INFO_RE.search(page or "")
    if not match:
        return {}
    raw = match.group(1).strip()
    # ajaxpipe 返回的是被二次转义的 JSON 片段。
    raw = raw.replace('\\\\"', '\\"').replace('\\"', '"')
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _first_str(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _timestamp(value: Any) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return int(time.mktime(time.strptime(value.strip(), fmt)))
        except ValueError:
            continue
    return None


SPEC = ParserSpec(
    code="acfun",
    display_name="AcFun",
    patterns=(
        re.compile(r"https?://(?:www\.|m\.)?acfun\.cn/v/ac\d+", re.I),
    ),
    parse=parse,
    referer=ACFUN_REFERER,
)

register_parser(SPEC)

"""微博解析：状态、视频、文章和 mapp 短链。"""

from __future__ import annotations

import html
import json
import re
from email.utils import parsedate_to_datetime
from time import mktime, strptime, time
from typing import Any, Mapping
from urllib.parse import urlencode
from uuid import uuid4

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

WEIBO_REFERER = "https://weibo.com/"
TAG_RE = re.compile(r"<[^>]+>")
BR_RE = re.compile(r"<br\s*/?>", re.I)
STATUS_ID_RE = re.compile(r"/(?:status|detail)/([0-9A-Za-z]+)")
USER_STATUS_RE = re.compile(r"weibo\.(?:cn|com)/\d+/([0-9A-Za-z]+)")
TV_MID_RE = re.compile(r"mid=(\d+)")
FID_RE = re.compile(r"[?&]fid=(\d+:\d+)")
ARTICLE_ID_RE = re.compile(r"id=(\d+)|/id/(\d+)")

SPEC = ParserSpec(
    code="weibo",
    display_name="微博",
    patterns=(
        re.compile(r"https?://weibo\.com/tv/show/\d{4}:\d+", re.I),
        re.compile(r"https?://video\.weibo\.com/show\?[^\s]*fid=\d+:\d+", re.I),
        re.compile(r"https?://(?:m\.)?weibo\.(?:cn|com)/(?:status|detail|\d+)/[0-9A-Za-z]+", re.I),
        re.compile(r"https?://mapp\.api\.weibo\.cn/fx/[A-Za-z0-9]+\.html", re.I),
        re.compile(r"https?://(?:card\.)?weibo\.com/(?:ttarticle|article)/", re.I),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer=WEIBO_REFERER,
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", WEIBO_REFERER)
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    if "mapp.api.weibo.cn" in url:
        return _parse_short_link(url, context, headers, timeout, client)

    if "/tv/show/" in url:
        match = TV_MID_RE.search(url)
        if not match:
            raise LinkParseError("微博视频链接缺少 mid")
        return _parse_status(_mid2id(match.group(1)), url, headers, timeout, client)

    if "video.weibo.com/show" in url:
        match = FID_RE.search(url)
        if not match:
            raise LinkParseError("微博视频链接缺少 fid")
        return _parse_fid(match.group(1), url, headers, timeout, client)

    if "/ttarticle/" in url or "/article/" in url:
        match = ARTICLE_ID_RE.search(url)
        if not match:
            raise LinkParseError("微博文章链接缺少编号")
        article_id = match.group(1) or match.group(2)
        return _parse_article(article_id, url, headers, timeout, client)

    weibo_id = _status_id(url)
    if not weibo_id:
        raise LinkParseError("微博链接缺少状态编号")
    return _parse_status(weibo_id, url, headers, timeout, client)


def _parse_short_link(
    url: str,
    context: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    try:
        final_url = client.request(
            "GET",
            url,
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
            max_redirects=5,
        ).url
    except PluginHttpError as exc:
        raise LinkParseError("微博短链展开失败") from exc
    if not final_url or final_url == url:
        raise LinkParseError("微博短链无法识别")
    return parse(final_url, context, client)


def _parse_status(
    weibo_id: str,
    source_url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    # 状态接口不携带 Cookie，避免登录态被二次跳转带出。
    api_headers = {key: value for key, value in headers.items() if key.lower() != "cookie"}
    api_headers.update(
        {
            "Accept": "application/json, text/plain, */*",
            "Referer": f"https://m.weibo.cn/detail/{weibo_id}",
            "Origin": "https://m.weibo.cn",
            "X-Requested-With": "XMLHttpRequest",
            "MWeibo-Pwa": "1",
        }
    )
    api_url = f"https://m.weibo.cn/statuses/show?id={weibo_id}&_={int(time() * 1000)}"
    try:
        response = client.request(
            "GET",
            api_url,
            headers=api_headers,
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
            max_redirects=0,
        )
    except PluginHttpError as exc:
        raise LinkParseError("微博状态请求失败") from exc
    if response.status_code != 200:
        raise LinkParseError(f"微博状态获取失败 HTTP {response.status_code}")
    try:
        payload = json.loads(response.text)
    except ValueError as exc:
        raise LinkParseError("微博状态数据格式无效") from exc
    data = payload.get("data") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping) or not data:
        raise LinkParseError("微博内容不存在或已删除")
    return _build_status(data, source_url)


def _parse_fid(
    fid: str,
    source_url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    request_headers = dict(headers)
    request_headers.update(
        {
            "Referer": f"https://h5.video.weibo.com/show/{fid}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
    )
    body = 'data={"Component_Play_Playinfo":{"oid":"' + fid + '"}}'
    try:
        response = client.request(
            "POST",
            f"https://h5.video.weibo.com/api/component?page=/show/{fid}",
            headers=request_headers,
            body=body,
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
            max_redirects=0,
        )
    except PluginHttpError as exc:
        raise LinkParseError("微博视频接口请求失败") from exc
    if response.status_code >= 400:
        raise LinkParseError(f"微博视频接口 HTTP {response.status_code}")
    try:
        payload = json.loads(response.text)
    except ValueError as exc:
        raise LinkParseError("微博视频数据格式无效") from exc
    data = payload.get("data", {}).get("Component_Play_Playinfo") if isinstance(payload, Mapping) else None
    if not isinstance(data, Mapping) or not data:
        raise LinkParseError("微博视频数据为空")

    user = data.get("reward", {}).get("user", {}) if isinstance(data.get("reward"), Mapping) else {}
    author = str(user.get("name") or "").strip() if isinstance(user, Mapping) else ""
    avatar = str(user.get("profile_image_url") or "").strip() if isinstance(user, Mapping) else ""
    text = _clean_text(data.get("text"))
    title = str(data.get("title") or "").strip()

    cover = _absolute_url(data.get("cover_image"))
    video = _first_url_list(data.get("urls")) or _absolute_url(data.get("stream_url"))
    media: list[LinkMedia] = []
    if video:
        media.append(
            LinkMedia(
                kind="video",
                url=video,
                cover_url=cover,
                title=title,
                headers={"Referer": "https://h5.video.weibo.com/"},
            )
        )
    return LinkParseResult(
        platform="weibo",
        display_name="微博",
        title=title,
        text=text[:1500],
        author=author,
        avatar_url=avatar,
        url=source_url,
        timestamp=None,
        media=tuple(media),
    )


def _parse_article(
    article_id: str,
    source_url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    params = {"_rid": str(uuid4()), "id": article_id, "_t": int(time() * 1000)}
    request_headers = dict(headers)
    request_headers.update(
        {
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": "https://card.weibo.com/",
        }
    )
    try:
        response = client.request(
            "POST",
            "https://card.weibo.com/article/m/aj/detail",
            headers=request_headers,
            body=urlencode(params),
            total_timeout_seconds=timeout,
            max_response_bytes=8 * 1024 * 1024,
            max_redirects=0,
        )
    except PluginHttpError as exc:
        raise LinkParseError("微博文章请求失败") from exc
    if response.status_code >= 400:
        raise LinkParseError(f"微博文章接口 HTTP {response.status_code}")
    try:
        payload = json.loads(response.text)
    except ValueError as exc:
        raise LinkParseError("微博文章数据格式无效") from exc
    if not isinstance(payload, Mapping) or payload.get("msg") != "success":
        raise LinkParseError("微博文章不存在或已删除")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise LinkParseError("微博文章数据为空")

    user = data.get("userinfo") if isinstance(data.get("userinfo"), Mapping) else {}
    text_parts, images = _article_blocks(str(data.get("content") or ""))
    text = "\n".join(text_parts)[:1500]
    media = tuple(LinkMedia(kind="image", url=image) for image in images)
    return LinkParseResult(
        platform="weibo",
        display_name="微博文章",
        title=str(data.get("title") or "").strip(),
        text=text,
        author=str(user.get("screen_name") or "").strip(),
        avatar_url=_absolute_url(user.get("profile_image_url")),
        url=str(data.get("url") or source_url).strip(),
        timestamp=_safe_int(data.get("create_at_unix")),
        media=media,
    )


def _build_status(data: Mapping[str, Any], source_url: str) -> LinkParseResult:
    user = data.get("user") if isinstance(data.get("user"), Mapping) else {}
    page_info = data.get("page_info") if isinstance(data.get("page_info"), Mapping) else {}
    title = str(page_info.get("title") or data.get("status_title") or "").strip()

    images = [
        str((item.get("large") or {}).get("url") or "").strip()
        for item in (data.get("pics") or [])
        if isinstance(item, Mapping) and isinstance(item.get("large"), Mapping)
    ]
    images = [image for image in images if image]

    video_url = ""
    urls = page_info.get("urls") if isinstance(page_info.get("urls"), Mapping) else {}
    for key in ("mp4_720p_mp4", "mp4_hd_mp4", "mp4_ld_mp4"):
        candidate = _absolute_url(urls.get(key))
        if candidate:
            video_url = candidate
            break
    page_pic = page_info.get("page_pic") if isinstance(page_info.get("page_pic"), Mapping) else {}

    media: list[LinkMedia] = []
    if video_url:
        media.append(
            LinkMedia(
                kind="video",
                url=video_url,
                cover_url=_absolute_url(page_pic.get("url")),
                headers={"Referer": WEIBO_REFERER},
            )
        )
    else:
        media.extend(LinkMedia(kind="image", url=image) for image in images)

    extra_text = ""
    repost = data.get("retweeted_status")
    if isinstance(repost, Mapping) and repost:
        repost_user = repost.get("user") if isinstance(repost.get("user"), Mapping) else {}
        repost_name = str(repost_user.get("screen_name") or "").strip()
        repost_text = _clean_text(repost.get("text"))
        extra_text = f"转发 @{repost_name}: {repost_text}".strip()
        repost_page = repost.get("page_info") if isinstance(repost.get("page_info"), Mapping) else {}
        repost_video = ""
        repost_urls = repost_page.get("urls") if isinstance(repost_page.get("urls"), Mapping) else {}
        for key in ("mp4_720p_mp4", "mp4_hd_mp4", "mp4_ld_mp4"):
            repost_video = _absolute_url(repost_urls.get(key))
            if repost_video:
                break
        if repost_video:
            repost_pic = repost_page.get("page_pic") if isinstance(repost_page.get("page_pic"), Mapping) else {}
            media.append(
                LinkMedia(
                    kind="video",
                    url=repost_video,
                    cover_url=_absolute_url(repost_pic.get("url")),
                    headers={"Referer": WEIBO_REFERER},
                )
            )
        else:
            for item in repost.get("pics") or []:
                if isinstance(item, Mapping) and isinstance(item.get("large"), Mapping):
                    url = str(item["large"].get("url") or "").strip()
                    if url:
                        media.append(LinkMedia(kind="image", url=url))

    return LinkParseResult(
        platform="weibo",
        display_name="微博",
        title=title,
        text=_clean_text(data.get("text"))[:1500],
        author=str(user.get("screen_name") or "").strip(),
        avatar_url=_absolute_url(user.get("profile_image_url")),
        url=source_url,
        timestamp=_parse_timestamp(data.get("created_at")),
        media=tuple(media),
        extra_text=extra_text[:500],
    )


def _status_id(url: str) -> str:
    match = STATUS_ID_RE.search(url or "") or USER_STATUS_RE.search(url or "")
    return match.group(1) if match else ""


def _article_blocks(content_html: str) -> tuple[list[str], list[str]]:
    text_parts: list[str] = []
    images: list[str] = []
    token_re = re.compile(r"<img\b[^>]*>|<p\b[^>]*>.*?</p>", re.S | re.I)
    for match in token_re.finditer(content_html or ""):
        token = match.group(0)
        if token.lower().startswith("<img"):
            src = _attr(token, "src")
            url = _absolute_url(src)
            if url and url not in images:
                images.append(url)
            continue
        text = _clean_text(token)
        if text:
            text_parts.append(text)
    if not text_parts and not images:
        text = _clean_text(content_html)
        if text:
            text_parts.append(text)
    return text_parts, images


def _clean_text(raw: Any) -> str:
    value = BR_RE.sub("\n", str(raw or ""))
    value = TAG_RE.sub("", value)
    value = html.unescape(value).replace("\u200b", "")
    lines = [line.strip() for line in value.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _attr(tag: str, name: str) -> str:
    match = re.search(rf'{re.escape(name)}\s*=\s*["\']([^"\']*)["\']', tag, re.I)
    return match.group(1) if match else ""


def _absolute_url(value: Any) -> str:
    url = str(value or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        return f"https:{url}"
    return url if url.startswith(("http://", "https://")) else ""


def _first_url_list(value: Any) -> str:
    if isinstance(value, Mapping):
        for item in value.values():
            url = _absolute_url(item)
            if url:
                return url
    return ""


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_timestamp(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            return int(parsed.timestamp())
    except (TypeError, ValueError, OverflowError):
        pass
    try:
        return int(mktime(strptime(text, "%a %b %d %H:%M:%S %z %Y")))
    except ValueError:
        return None


def _base62_encode(number: int) -> str:
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if number == 0:
        return "0"
    result = ""
    while number > 0:
        result = alphabet[number % 62] + result
        number //= 62
    return result


def _mid2id(mid: str) -> str:
    from math import ceil

    value = str(mid)[::-1]
    size = ceil(len(value) / 7)
    chunks: list[str] = []
    for index in range(size):
        chunk = value[index * 7:(index + 1) * 7][::-1]
        encoded = _base62_encode(int(chunk))
        if index < size - 1 and len(encoded) < 4:
            encoded = "0" * (4 - len(encoded)) + encoded
        chunks.append(encoded)
    chunks.reverse()
    return "".join(chunks)


register_parser(SPEC)

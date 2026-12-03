"""NGA 解析：读取帖子首页标题、作者、正文和图片。"""

from __future__ import annotations

import html
import json
import re
import time
from typing import Any, Mapping

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

NGA_REFERER = "https://bbs.nga.cn/"
IMAGE_BASE = "https://img.nga.cn/attachments"
TID_RE = re.compile(r"[?&]tid=(\d+)")
GUEST_JS_RE = re.compile(r"document\.cookie\s*=\s*['\"]guestJs=([^;'\"]+)")
USER_INFO_RE = re.compile(r"commonui\.userInfo\.setAll\s*\(\s*(\{.*?\})\s*\)", re.S)

SPEC = ParserSpec(
    code="nga",
    display_name="NGA",
    patterns=(
        re.compile(r"https?://bbs\.nga\.cn/read\.php\?[^\s#]*\btid=\d+", re.I),
        re.compile(r"https?://ngabbs\.com/read\.php\?[^\s#]*\btid=\d+", re.I),
        re.compile(r"https?://nga\.178\.com/read\.php\?[^\s#]*\btid=\d+", re.I),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer=NGA_REFERER,
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    match = TID_RE.search(url or "")
    if not match:
        raise LinkParseError("NGA 链接缺少帖子编号")
    tid = match.group(1)
    page_url = f"https://bbs.nga.cn/read.php?tid={tid}"
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", NGA_REFERER)
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    try:
        response = client.request(
            "GET",
            page_url,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=8 * 1024 * 1024,
            max_redirects=3,
        )
        html_text = response.text
        if response.status_code == 403 and "guestJs" in html_text:
            retry = _retry_with_guest_cookie(page_url, html_text, headers, timeout, client)
            if retry is not None:
                response, html_text = retry
    except PluginHttpError as exc:
        raise LinkParseError("NGA 页面请求失败") from exc

    if response.status_code != 200:
        raise LinkParseError(f"NGA 页面获取失败 HTTP {response.status_code}")
    if "需要" in html_text and ("登录" in html_text or "请登录" in html_text):
        raise LinkParseError("NGA 页面需要登录后访问")

    title = _element_text(html_text, "postsubject0")
    content_html = _element_html(html_text, "postcontent0")
    if not title and not content_html:
        raise LinkParseError("NGA 页面结构无法识别")

    author = _author(html_text)
    timestamp = _timestamp(_element_text(html_text, "postdate0"))
    body_text, images = _content(content_html)

    return LinkParseResult(
        platform="nga",
        display_name="NGA",
        title=title,
        text=body_text[:1500],
        author=author,
        url=page_url,
        timestamp=timestamp,
        media=tuple(
            LinkMedia(kind="image", url=image, headers={"Referer": NGA_REFERER})
            for image in images
        ),
    )


def _retry_with_guest_cookie(
    page_url: str,
    page: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
):
    match = GUEST_JS_RE.search(page)
    if not match:
        return None
    cookie = f"guestJs={match.group(1)}; lastpath=0"
    existing = ""
    for key, value in headers.items():
        if key.lower() == "cookie" and value:
            existing = str(value)
            break
    retry_headers = dict(headers)
    retry_headers["Cookie"] = f"{existing}; {cookie}" if existing else cookie
    retry_url = f"{page_url}&rand={int(time.time() * 1000) % 1000}"
    try:
        response = client.request(
            "GET",
            retry_url,
            headers=retry_headers,
            total_timeout_seconds=timeout,
            max_response_bytes=8 * 1024 * 1024,
            max_redirects=3,
        )
    except PluginHttpError as exc:
        raise LinkParseError("NGA 页面重试失败") from exc
    return response, response.text


def _element_html(page: str, element_id: str) -> str:
    match = re.search(
        rf'<([a-zA-Z0-9]+)[^>]*\bid=["\']{re.escape(element_id)}["\'][^>]*>',
        page,
        re.I,
    )
    if not match:
        return ""
    tag = match.group(1)
    start = match.end()
    depth = 1
    for token in re.finditer(rf"</?{re.escape(tag)}\b[^>]*>", page[start:], re.I):
        raw = token.group(0)
        if raw.startswith("</"):
            depth -= 1
            if depth == 0:
                return page[start:start + token.start()]
        elif not raw.endswith("/>"):
            depth += 1
    return page[start:]


def _element_text(page: str, element_id: str) -> str:
    return _clean_text(_element_html(page, element_id))


def _author(page: str) -> str:
    match = re.search(
        r'<a[^>]*\bid=["\']postauthor0["\'][^>]*>',
        page,
        re.I,
    )
    if not match:
        return ""
    href = _attr(match.group(0), "href")
    uid_match = re.search(r"[?&]uid=(\d+)", href)
    if not uid_match:
        return ""
    uid = uid_match.group(1)
    script_match = USER_INFO_RE.search(page)
    if not script_match:
        return ""
    try:
        users = json.loads(script_match.group(1))
    except ValueError:
        return ""
    entry = users.get(uid) if isinstance(users, Mapping) else None
    return str(entry.get("username") or "").strip() if isinstance(entry, Mapping) else ""


def _content(content_html: str) -> tuple[str, list[str]]:
    raw = html.unescape(content_html or "")
    images: list[str] = []

    for url in re.findall(r"\[img\](.*?)\[/img\]", raw, re.S | re.I):
        normalized = _image_url(url.strip())
        if normalized and normalized not in images:
            images.append(normalized)
    for url in re.findall(r'<img[^>]+src=["\']([^"\']+)', raw, re.I):
        normalized = _image_url(url)
        if normalized and normalized not in images:
            images.append(normalized)

    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return _clean_nga_text(text), images


def _image_url(value: str) -> str:
    url = html.unescape(str(value or "")).strip().strip("\"'")
    if not url:
        return ""
    if url.startswith("//"):
        return f"https:{url}"
    if url.startswith(("http://", "https://")):
        return url
    if url.startswith("./"):
        return f"{IMAGE_BASE}{url[1:]}"
    return f"{IMAGE_BASE}/{url.lstrip('/')}"


def _clean_text(raw: str) -> str:
    value = html.unescape(str(raw or ""))
    value = re.sub(r"<br\s*/?>", "\n", value, flags=re.I)
    value = re.sub(r"<[^>]+>", "", value)
    value = re.sub(r"[ \t]+", " ", value)
    lines = [line.strip() for line in value.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _clean_nga_text(text: str, max_length: int = 500) -> str:
    rules: list[tuple[str, str, int]] = [
        (r"\[img\][^\[\]]*\[/img\]", "", 0),
        (r"\[img\][^\[\]]*", "", 0),
        (r"\[url=[^\]]*\]([^\[]*?)\[/url\]", r"\1", 0),
        (r"\[url\]([^\[]*?)\[/url\]", r"\1", 0),
        (r"\[quote\].*?\[/quote\]", "", re.DOTALL),
        (r"\[(b|i|u)\](.*?)\[/\1\]", r"\2", re.DOTALL),
        (r"\[(color|size)=[^\]]*\](.*?)\[/\1\]", r"\2", re.DOTALL),
        (r"\[[^]]+\]", "", 0),
        (r"\n{3,}", "\n\n", 0),
        (r"[ \t]+", " ", 0),
        (r"\n\s+\n", "\n\n", 0),
    ]
    value = text
    for pattern, replacement, flags in rules:
        value = re.sub(pattern, replacement, value, flags=flags)
    value = value.strip()
    if len(value) > max_length:
        value = value[:max_length] + "..."
    return value


def _attr(tag: str, name: str) -> str:
    match = re.search(rf'{re.escape(name)}\s*=\s*["\']([^"\']*)["\']', tag, re.I)
    return match.group(1) if match else ""


def _timestamp(value: str) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return int(time.mktime(time.strptime(text, "%Y-%m-%d %H:%M")))
    except ValueError:
        return None


register_parser(SPEC)

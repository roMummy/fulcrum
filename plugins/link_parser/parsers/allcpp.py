"""CPP 无差别同人站（allcpp.cn）解析：展品、图文和 icp.red 短链。"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Mapping
from urllib.parse import urlencode, urljoin, urlsplit

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

PIC_CDN = "https://imagecdn3.allcpp.cn"
SITE_BASE = "https://www.allcpp.cn/"
CPP_REFERER = SITE_BASE
EXHIBIT_ID_RE = re.compile(r"allcpp\.cn/d/(\d+)", re.I)
WORK_ID_RE = re.compile(r"allcpp\.cn/w/(\d+)", re.I)

SPEC = ParserSpec(
    code="allcpp",
    display_name="CPP无差别同人站",
    patterns=(
        re.compile(r"https?://icp\.red/[A-Za-z0-9]+", re.I),
        re.compile(r"https?://(?:www\.|m\.)?allcpp\.cn/d/\d+", re.I),
        re.compile(r"https?://(?:www\.|m\.)?allcpp\.cn/w/\d+", re.I),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer=CPP_REFERER,
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", CPP_REFERER)
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    if "icp.red" in url:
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
            raise LinkParseError("CPP 短链展开失败") from exc
        if not final_url or final_url == url:
            raise LinkParseError("CPP 短链无法识别")
        url = final_url

    if match := EXHIBIT_ID_RE.search(url):
        return _parse_exhibit(match.group(1), headers, timeout, client)
    if match := WORK_ID_RE.search(url):
        return _parse_work(match.group(1), headers, timeout, client, context)
    raise LinkParseError("CPP 链接无法识别")


def _parse_exhibit(
    did: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    page_url = f"https://www.allcpp.cn/d/{did}.do"
    page = _fetch_page(page_url, headers, timeout, client)
    info = _parse_page(page)

    title = info["title"] or f"展品 {did}"
    gallery, external_links = _extract_gallery_content(
        _fetch_gallery(did, headers, timeout, client)
    )
    info["external_links"].extend(external_links)

    public_images = _collect_images(info["cover"], [])
    protected_images = _collect_images(None, gallery + info["sample_images"])
    public_keys = {url.split("?", 1)[0] for url in public_images}
    protected_images = [
        url for url in protected_images if url.split("?", 1)[0] not in public_keys
    ]

    media: list[LinkMedia] = [
        LinkMedia(kind="image", url=url, headers={"Referer": page_url})
        for url in public_images
    ]
    protected_headers = _protected_headers(headers, page_url)
    media.extend(
        LinkMedia(kind="image", url=url, headers=protected_headers)
        for url in protected_images
    )

    text = _build_text(info, title)
    return LinkParseResult(
        platform="allcpp",
        display_name="CPP无差别同人站",
        title=title,
        text=text[:1500],
        author=info["author_name"] or "",
        url=page_url,
        media=tuple(media),
    )


def _parse_work(
    wid: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
    context: Mapping[str, Any],
) -> LinkParseResult:
    page_url = f"https://www.allcpp.cn/w/{wid}.do"
    work = _fetch_work(wid, headers, timeout, client)
    info = _parse_work_data(work)

    raw_title = info.get("title")
    title = raw_title if isinstance(raw_title, str) and raw_title.strip() else f"图文 {wid}"
    platform_config = context.get("platform_config") or {}
    show_content = _as_bool(platform_config.get("show_work_content"), default=False)
    max_length = _as_int(platform_config.get("text_max_length"), default=100)

    image_urls = _collect_images(None, info["pics"])
    media = tuple(
        LinkMedia(kind="image", url=url, headers={"Referer": page_url})
        for url in image_urls
    )
    text = _build_work_text(
        info,
        title,
        show_work_content=show_content,
        max_length=max_length,
    )
    return LinkParseResult(
        platform="allcpp",
        display_name="CPP无差别同人站",
        title=title,
        text=(text or "")[:1500],
        author=info["author_name"] or "",
        avatar_url=info["author_avatar"] or "",
        url=page_url,
        media=media,
    )


def _fetch_page(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> str:
    try:
        response = client.request(
            "GET",
            url,
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=8 * 1024 * 1024,
            max_redirects=3,
        )
    except PluginHttpError as exc:
        raise LinkParseError("CPP 页面请求失败") from exc
    if response.status_code >= 400:
        raise LinkParseError(f"CPP 页面获取失败 HTTP {response.status_code}")
    return response.text


def _fetch_gallery(
    did: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> list[dict[str, Any]]:
    query = urlencode({"pageindex": 1, "pagesize": 20, "id": did, "_plat": "web"})
    try:
        response = client.request(
            "GET",
            f"https://www.allcpp.cn/allcpp/doujinshi/contribute/getList.do?{query}",
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
            max_redirects=3,
        )
    except PluginHttpError:
        return []
    if response.status_code >= 400:
        return []
    try:
        payload = json.loads(response.text)
    except ValueError:
        return []
    return payload if isinstance(payload, list) else []


def _fetch_work(
    wid: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> dict[str, Any]:
    try:
        response = client.request(
            "GET",
            f"https://works.allcpp.cn/rest/works/{wid}",
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
            max_redirects=3,
        )
    except PluginHttpError as exc:
        raise LinkParseError(f"CPP 图文 {wid} 请求失败") from exc
    if response.status_code >= 400:
        raise LinkParseError(f"CPP 图文 {wid} 不存在或已删除")
    try:
        payload = json.loads(response.text)
    except ValueError as exc:
        raise LinkParseError(f"CPP 图文 {wid} 数据格式无效") from exc
    if not isinstance(payload, dict) or not payload.get("id"):
        raise LinkParseError(f"CPP 图文 {wid} 不存在或已删除")
    return payload


def _parse_page(page: str) -> dict[str, Any]:
    info: dict[str, Any] = {
        "title": None,
        "cover": None,
        "tags": [],
        "heat": None,
        "status": None,
        "author_name": None,
        "detail_text": None,
        "sample_images": [],
        "external_links": [],
        "is_logged_in": False,
    }

    if match := re.search(r'<h1 class="djs-info-title">(.*?)</h1>', page, re.S):
        info["title"] = _clean_text(match.group(1))

    if match := re.search(r"var IS_USER_TRUENAME=(\w+);", page):
        info["is_logged_in"] = match.group(1).lower() == "true"

    info["external_links"].extend(_extract_trial_url_variables(page))

    if match := re.search(r'<a class="djs-info-cover"[^>]*href="([^"]+)"', page):
        info["cover"] = _normalize_page_url(match.group(1))

    if match := re.search(r'<ul class="djs-info-tag">(.*?)</ul>', page, re.S):
        tags = [
            _clean_text(item)
            for item in re.findall(r"<li[^>]*>(.*?)</li>", match.group(1), re.S)
        ]
        info["tags"] = [tag for tag in tags if tag]

    if match := re.search(r'class="djs-info-hot-txt">(.*?)</label>', page, re.S):
        if span := re.search(r"<span>([^<]+)</span>", match.group(1)):
            info["heat"] = span.group(1).strip()

    if match := re.search(r'class="sell-url[^"]*"[^>]*>(.*?)</a>', page, re.S):
        info["status"] = _clean_text(match.group(1))

    if match := re.search(r'<div[^>]*id="djs-create-user"[^>]*>(.*?)</div>', page, re.S):
        uploader = match.group(0)
        if title_match := re.search(r'title="([^"]+)"', uploader):
            info["author_name"] = title_match.group(1).strip()
        elif label_match := re.search(r"<label[^>]*>(.*?)</label>", uploader, re.S):
            info["author_name"] = _clean_text(label_match.group(1))

    if match := re.search(r'<div class="djs-tab-box info[^"]*"[^>]*>(.*?)</div>', page, re.S):
        detail_block = match.group(1)
        if paragraph := re.search(r"<p[^>]*>(.*?)</p>", detail_block, re.S):
            info["detail_text"] = _clean_detail(paragraph.group(1))
        info["sample_images"] = [
            url
            for raw in re.findall(r'<img[^>]*src="([^"]+)"', detail_block)
            if (url := _build_content_pic_url(raw))
        ]
        info["external_links"].extend(_extract_external_links(detail_block))

    info["external_links"] = _deduplicate_links(info["external_links"])
    return info


def _parse_work_data(work: Mapping[str, Any]) -> dict[str, Any]:
    user = work.get("user") if isinstance(work.get("user"), Mapping) else {}
    face = user.get("face") if isinstance(user.get("face"), Mapping) else {}
    author_name = user.get("nickname")
    author_avatar = face.get("picUrl")

    info: dict[str, Any] = {
        "title": work.get("name"),
        "author_name": author_name if isinstance(author_name, str) else None,
        "author_avatar": _build_face_url(author_avatar if isinstance(author_avatar, str) else ""),
        "theme": work.get("theme"),
        "type_label": _work_type_label(work.get("type")),
        "hot": work.get("hotCount"),
        "tags": [],
        "foreword": None,
        "content": None,
        "pics": [],
    }

    tags = work.get("tags")
    if isinstance(tags, list):
        info["tags"] = [
            item.get("tag")
            for item in tags
            if isinstance(item, dict) and item.get("tag")
        ]

    foreword = work.get("foreword")
    if isinstance(foreword, str) and foreword.strip():
        info["foreword"] = _clean_detail(foreword)

    content = work.get("content")
    if isinstance(content, str) and content.strip():
        info["pics"].extend(_extract_content_images(content))
        info["content"] = _clean_detail(content)

    pics = work.get("pics")
    if isinstance(pics, list):
        for item in pics:
            if not isinstance(item, dict):
                continue
            pic = item.get("pic")
            pic_url = pic.get("picUrl") if isinstance(pic, dict) else None
            url = _build_pic_url(str(pic_url) if pic_url else "")
            if url:
                info["pics"].append(url)
    return info


def _work_type_label(work_type: Any) -> str | None:
    if work_type == 0:
        return "图片"
    if work_type == 1:
        return "文字"
    return None


def _extract_content_images(content: str) -> list[str]:
    images: list[str] = []
    for src in re.findall(r'<img[^>]*src="([^"]+)"', content):
        url = _build_content_pic_url(src)
        if url:
            images.append(url)
    return images


def _extract_gallery_content(
    data: list[dict[str, Any]],
) -> tuple[list[str], list[str]]:
    images: list[str] = []
    external_links: list[str] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        works = item.get("works")
        if not isinstance(works, dict):
            continue
        content = works.get("content")
        if isinstance(content, str):
            external_links.extend(_extract_external_links(content))
        pics = works.get("pics")
        if not isinstance(pics, list):
            continue
        for item_pic in pics:
            if not isinstance(item_pic, dict):
                continue
            pic = item_pic.get("pic")
            pic_url = pic.get("picUrl") if isinstance(pic, dict) else None
            if not pic_url:
                pic_url = item_pic.get("picUrl")
            url = _build_pic_url(str(pic_url) if pic_url else "")
            if url:
                images.append(url)
    return images, _deduplicate_links(external_links)


def _build_text(info: dict[str, Any], title: str) -> str:
    parts: list[str] = []
    if title:
        parts.append(title)
    if info.get("author_name"):
        parts.append(f"作者：{info['author_name']}")
    if info.get("tags"):
        parts.append("标签：" + " · ".join(info["tags"]))
    if info.get("heat"):
        parts.append(f"总热度：{info['heat']}")
    if info.get("status"):
        parts.append(f"状态：{info['status']}")
    if info.get("detail_text"):
        parts.append(info["detail_text"])
    if links := info.get("external_links"):
        parts.append("试阅外部链接：\n" + "\n".join(links))
    if not info.get("is_logged_in"):
        parts.append("（未登录，无法获取完整展品详情与图集，配置 Cookie 后可查看）")
    return "\n".join(parts)


def _build_work_text(
    info: dict[str, Any],
    title: str,
    *,
    show_work_content: bool,
    max_length: int,
) -> str:
    parts: list[str] = []
    if title:
        parts.append(title)
    if info.get("author_name"):
        parts.append(f"作者：{info['author_name']}")
    if info.get("theme"):
        parts.append(f"主题：{info['theme']}")
    if info.get("type_label"):
        parts.append(f"类型：{info['type_label']}")
    if info.get("tags"):
        parts.append("标签：" + " · ".join(info["tags"]))
    if info.get("hot"):
        parts.append(f"热度：{info['hot']}")
    if info.get("foreword"):
        parts.append(info["foreword"])
    if info.get("content") and (info.get("type_label") != "文字" or show_work_content):
        parts.append(info["content"])
    text = "\n".join(parts)
    if (
        text
        and info.get("type_label") == "文字"
        and max_length > 0
        and len(text) > max_length
    ):
        text = text[: max_length - 1] + "…"
    return text


def _collect_images(cover: str | None, gallery: list[str]) -> list[str]:
    images: list[str] = []
    seen: set[str] = set()
    for url in ([cover] if cover else []) + gallery:
        key = url.split("?", 1)[0]
        if key in seen:
            continue
        seen.add(key)
        images.append(url)
    return images


def _protected_headers(headers: Mapping[str, str], page_url: str) -> dict[str, str]:
    result = {"Referer": page_url}
    for key, value in headers.items():
        if key.lower() == "cookie" and value:
            result["Cookie"] = str(value)
            break
    return result


def _build_pic_url(raw: str) -> str | None:
    value = html.unescape(raw or "").strip()
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        return value
    if value.startswith("//"):
        return f"https:{value}"
    if value.startswith("/upload/"):
        return f"{PIC_CDN}{value}"
    if value.startswith("upload/"):
        return f"{PIC_CDN}/{value}"
    return f"{PIC_CDN}/upload/{value.lstrip('/')}"


def _build_face_url(raw: str) -> str | None:
    value = html.unescape(raw or "").strip()
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        return value
    if value.startswith("//"):
        return f"https:{value}"
    if value.startswith("/face/"):
        return f"{PIC_CDN}{value}"
    if value.startswith("face/"):
        return f"{PIC_CDN}/{value}"
    return f"{PIC_CDN}/face/{value.lstrip('/')}"


def _build_content_pic_url(raw: str) -> str | None:
    value = html.unescape(raw or "").strip()
    if not value:
        return None
    if value.startswith(("http://", "https://")):
        return value
    if value.startswith("//"):
        return f"https:{value}"
    return f"{PIC_CDN}/{value.lstrip('/')}"


def _normalize_page_url(raw: str) -> str | None:
    value = html.unescape(raw or "").strip()
    if not value:
        return None
    url = urljoin(SITE_BASE, value)
    return url if url.startswith(("http://", "https://")) else None


def _extract_external_links(content: str) -> list[str]:
    raw_links = re.findall(r"(?:https?:)?//[^\s<>\"']+", html.unescape(content or ""))
    raw_links = [
        f"https:{url}" if url.startswith("//") else url for url in raw_links
    ]
    return _deduplicate_links(raw_links)


def _extract_trial_url_variables(content: str) -> list[str]:
    values = re.findall(
        r"(?:shiyueUrl|otherUrl)\s*[:=]\s*[\"']([^\"']+)[\"']",
        html.unescape(content or ""),
    )
    values = [f"https:{url}" if url.startswith("//") else url for url in values]
    return _deduplicate_links(values)


def _deduplicate_links(links: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in links:
        url = raw.rstrip(".,;:!?)】）〉》")
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme not in ("http", "https")
            or not host
            or host == "allcpp.cn"
            or host.endswith(".allcpp.cn")
            or url in seen
        ):
            continue
        seen.add(url)
        result.append(url)
    return result


def _clean_text(text: str) -> str:
    value = html.unescape(text or "")
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def _clean_detail(text: str) -> str:
    value = html.unescape(text or "")
    value = re.sub(r"<br\s*/?>", "\n", value)
    value = re.sub(r"</p>", "\n", value)
    value = re.sub(r"<[^>]+>", "", value)
    lines = [line.strip() for line in value.split("\n")]
    return "\n".join(line for line in lines if line)


def _as_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _as_int(value: Any, *, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


register_parser(SPEC)

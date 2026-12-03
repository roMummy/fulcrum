"""知乎解析：文章、回答、问题和想法；反爬拦截时降级为链接卡片。"""

from __future__ import annotations

import html
import json
import re
from typing import Any, Mapping
from urllib.parse import urljoin

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

ZHIHU_REFERER = "https://www.zhihu.com/"
INITIAL_DATA_RE = re.compile(
    r'<script[^>]*id=["\']js-initialData["\'][^>]*>(.*?)</script>',
    re.S | re.I,
)
ARTICLE_ID_RE = re.compile(r"/p/(\d+)")
ANSWER_RE = re.compile(r"/question/(\d+)/answer/(\d+)")
QUESTION_ID_RE = re.compile(r"/question/(\d+)")
PIN_ID_RE = re.compile(r"/pin/(\d+)")
MEDIA_TAG_RE = re.compile(r"<(?:img|video|source)\b[^>]*>", re.I)
VIDEO_URL_KEYS = {
    "playurl",
    "playurlhd",
    "videourl",
    "originvideourl",
    "videoplayurl",
    "playlist",
    "src",
}

SPEC = ParserSpec(
    code="zhihu",
    display_name="知乎",
    patterns=(
        re.compile(r"https?://zhuanlan\.zhihu\.com/p/\d+", re.I),
        re.compile(r"https?://(?:www\.)?zhihu\.com/question/\d+/answer/\d+", re.I),
        re.compile(r"https?://(?:www\.)?zhihu\.com/question/\d+", re.I),
        re.compile(r"https?://(?:www\.)?zhihu\.com/pin/\d+", re.I),
    ),
    parse=lambda url, context, client: parse(url, context, client),
    referer=ZHIHU_REFERER,
)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", ZHIHU_REFERER)
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    if "/pin/" in url:
        return _parse_pin(url, headers, timeout, client)
    if "/answer/" in url:
        return _parse_answer(url, headers, timeout, client)
    if "zhuanlan.zhihu.com" in url or "/p/" in url:
        return _parse_article(url, headers, timeout, client)
    if "/question/" in url:
        return _parse_question(url, headers, timeout, client)
    raise LinkParseError("知乎链接无法识别")


def _parse_article(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    match = ARTICLE_ID_RE.search(url)
    if not match:
        raise LinkParseError("知乎文章链接缺少编号")
    article_id = match.group(1)
    initial = _fetch_initial_data(url, headers, timeout, client)
    if not initial:
        return _fallback("知乎文章", "知乎文章", url)

    article = (_entities(initial).get("articles") or {}).get(article_id)
    if not isinstance(article, Mapping):
        return _fallback("知乎文章", "知乎文章", url)

    content = str(article.get("content") or "")
    body_text, images, videos = _content_media(content, url)
    text = body_text or str(article.get("excerpt") or "").strip()
    videos = _merge_videos(_state_videos(initial, url), videos)
    media = _build_media(images, videos)

    return LinkParseResult(
        platform="zhihu",
        display_name="知乎文章",
        title=str(article.get("title") or "知乎文章").strip(),
        text=text[:1500],
        author=_author_name(article.get("author")),
        avatar_url=_author_avatar(article.get("author")),
        url=url,
        timestamp=_safe_int(article.get("created")),
        media=tuple(media),
    )


def _parse_answer(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    match = ANSWER_RE.search(url)
    if not match:
        raise LinkParseError("知乎回答链接缺少编号")
    question_id, answer_id = match.group(1), match.group(2)
    initial = _fetch_initial_data(url, headers, timeout, client)
    if not initial:
        return _fallback("知乎回答", "知乎回答", url)

    entities = _entities(initial)
    answer = (entities.get("answers") or {}).get(answer_id)
    question = (entities.get("questions") or {}).get(question_id)
    if not isinstance(answer, Mapping):
        return _fallback("知乎回答", "知乎回答", url)

    content = str(answer.get("content") or "")
    body_text, images, videos = _content_media(content, url)
    text = body_text or str(answer.get("excerpt") or "").strip()
    videos = _merge_videos(_state_videos(initial, url), videos)
    title = str((question or {}).get("title") or "知乎回答").strip()

    return LinkParseResult(
        platform="zhihu",
        display_name="知乎回答",
        title=title,
        text=text[:1500],
        author=_author_name(answer.get("author")),
        avatar_url=_author_avatar(answer.get("author")),
        url=url,
        timestamp=_safe_int(answer.get("createdTime")),
        media=tuple(_build_media(images, videos)),
    )


def _parse_question(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    match = QUESTION_ID_RE.search(url)
    if not match:
        raise LinkParseError("知乎问题链接缺少编号")
    question_id = match.group(1)
    initial = _fetch_initial_data(url, headers, timeout, client)
    if not initial:
        return _fallback("知乎问题", "知乎问题", url)

    question = (_entities(initial).get("questions") or {}).get(question_id)
    if not isinstance(question, Mapping):
        return _fallback("知乎问题", "知乎问题", url)

    answer_id = _first_answer_id(initial, question_id)
    answer: Mapping[str, Any] = {}
    answer_initial = initial
    if answer_id:
        candidate = (_entities(initial).get("answers") or {}).get(answer_id)
        if isinstance(candidate, Mapping) and candidate.get("content"):
            answer = candidate
        else:
            answer_initial = _fetch_initial_data(
                f"https://www.zhihu.com/question/{question_id}/answer/{answer_id}",
                headers,
                timeout,
                client,
            ) or initial
            candidate = (_entities(answer_initial).get("answers") or {}).get(answer_id)
            if isinstance(candidate, Mapping):
                answer = candidate

    content = str(answer.get("content") or question.get("detail") or "")
    body_text, images, videos = _content_media(content, url)
    text = body_text or str(answer.get("excerpt") or "").strip()
    videos = _merge_videos(_state_videos(answer_initial, url), videos)

    return LinkParseResult(
        platform="zhihu",
        display_name="知乎问题",
        title=str(question.get("title") or "知乎问题").strip(),
        text=text[:1500],
        author=_author_name(answer.get("author")),
        avatar_url=_author_avatar(answer.get("author")),
        url=url,
        timestamp=_safe_int(answer.get("createdTime")),
        media=tuple(_build_media(images, videos)),
    )


def _parse_pin(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    match = PIN_ID_RE.search(url)
    if not match:
        raise LinkParseError("知乎想法链接缺少编号")
    pin_id = match.group(1)
    try:
        response = client.request(
            "GET",
            "https://www.zhihu.com/api/v4/pins/"
            f"{pin_id}?include=content,content_html,created_time,updated_time,author,origin_pin",
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
            max_redirects=3,
        )
    except PluginHttpError as exc:
        raise LinkParseError("知乎想法请求失败") from exc
    if response.status_code >= 400:
        return _fallback("知乎想法", "知乎想法", url)
    try:
        payload = json.loads(response.text)
    except ValueError:
        return _fallback("知乎想法", "知乎想法", url)
    if not isinstance(payload, Mapping):
        return _fallback("知乎想法", "知乎想法", url)

    content = payload.get("content_html") or payload.get("contentHtml")
    if not isinstance(content, str):
        content = ""
    raw_content = payload.get("content")
    if not content and isinstance(raw_content, str):
        content = raw_content
    body_text, images, videos = _content_media(content, url)
    title = body_text.splitlines()[0][:40] if body_text else "知乎想法"
    return LinkParseResult(
        platform="zhihu",
        display_name="知乎想法",
        title=title,
        text=body_text[:1500],
        author=_author_name(payload.get("author")),
        avatar_url=_author_avatar(payload.get("author")),
        url=url,
        timestamp=_safe_int(payload.get("created_time") or payload.get("updated_time")),
        media=tuple(_build_media(images, videos)),
    )


def _fetch_initial_data(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> dict[str, Any] | None:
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
        raise LinkParseError("知乎页面请求失败") from exc
    if response.status_code >= 400:
        return None
    return _extract_initial_data(response.text)


def _extract_initial_data(page: str) -> dict[str, Any] | None:
    match = INITIAL_DATA_RE.search(page or "")
    if not match:
        return None
    try:
        payload = json.loads(match.group(1))
    except ValueError:
        return None
    if not isinstance(payload, Mapping) or not isinstance(payload.get("initialState"), Mapping):
        return None
    return dict(payload)


def _entities(initial: Mapping[str, Any]) -> dict[str, Any]:
    state = initial.get("initialState") if isinstance(initial.get("initialState"), Mapping) else {}
    entities = state.get("entities") if isinstance(state.get("entities"), Mapping) else {}
    return dict(entities)


def _first_answer_id(initial: Mapping[str, Any], question_id: str) -> str:
    state = initial.get("initialState") if isinstance(initial.get("initialState"), Mapping) else {}
    answers = (state.get("question") or {}).get("answers") if isinstance(state.get("question"), Mapping) else {}
    item = answers.get(question_id) if isinstance(answers, Mapping) else {}
    ids = item.get("ids") if isinstance(item, Mapping) else []
    if isinstance(ids, list) and ids and isinstance(ids[0], Mapping) and ids[0].get("target"):
        return str(ids[0]["target"])
    return ""


def _content_media(content: str, page_url: str) -> tuple[str, list[str], list[str]]:
    markup = str(content or "")
    images: list[str] = []
    videos: list[str] = []
    for match in MEDIA_TAG_RE.finditer(markup):
        tag = match.group(0)
        candidate = _first_attr(tag, ("data-original", "data-actualsrc", "data-src", "src", "poster"))
        normalized = _normalize_url(candidate, page_url)
        if not normalized:
            continue
        if _looks_like_image(normalized):
            if normalized not in images:
                images.append(normalized)
        elif _looks_like_video(normalized):
            if normalized not in videos:
                videos.append(normalized)

    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "", markup, flags=re.S | re.I)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(?:p|div|li|h[1-6]|blockquote|figure)>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip(), images, videos


def _state_videos(initial: Mapping[str, Any], page_url: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    root = initial.get("initialState") if isinstance(initial.get("initialState"), Mapping) else initial

    def visit(value: Any, depth: int) -> None:
        if depth > 6 or len(found) >= 3:
            return
        if isinstance(value, Mapping):
            for key, nested in value.items():
                if isinstance(nested, str) and str(key).lower() in VIDEO_URL_KEYS:
                    normalized = _normalize_url(nested, page_url)
                    if normalized and _looks_like_video(normalized) and normalized not in seen:
                        seen.add(normalized)
                        found.append(normalized)
                visit(nested, depth + 1)
        elif isinstance(value, list):
            for item in value[:50]:
                visit(item, depth + 1)

    visit(root, 0)
    return found


def _merge_videos(*groups: list[str]) -> list[str]:
    merged: list[str] = []
    for group in groups:
        for url in group:
            if url and url not in merged:
                merged.append(url)
    return merged[:3]


def _build_media(images: list[str], videos: list[str]) -> list[LinkMedia]:
    media = [
        LinkMedia(kind="video", url=url, headers={"Referer": ZHIHU_REFERER})
        for url in videos
    ]
    media.extend(
        LinkMedia(kind="image", url=url, headers={"Referer": ZHIHU_REFERER})
        for url in images
    )
    return media


def _author_name(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    return str(value.get("name") or value.get("nickname") or "").strip()


def _author_avatar(value: Any) -> str:
    if not isinstance(value, Mapping):
        return ""
    return str(
        value.get("avatarUrl")
        or value.get("avatar_url")
        or value.get("avatar")
        or ""
    ).strip()


def _first_attr(tag: str, names: tuple[str, ...]) -> str:
    for name in names:
        match = re.search(rf'\b{re.escape(name)}\s*=\s*["\']([^"\']*)["\']', tag, re.I)
        if match and match.group(1).strip():
            return match.group(1)
    return ""


def _normalize_url(value: Any, page_url: str = "") -> str:
    url = html.unescape(str(value or "")).strip().strip("\"'")
    url = url.replace("\\u002F", "/").replace("\\/", "/").replace("&amp;", "&")
    if not url or url.startswith(("data:", "blob:")):
        return ""
    if url.startswith("//"):
        url = f"https:{url}"
    elif page_url and not re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", url):
        url = urljoin(page_url, url)
    return url if url.startswith(("http://", "https://")) else ""


def _looks_like_image(url: str) -> bool:
    if re.search(r"\.(mp4|m4v|mov|webm|m3u8)(?:$|[?#])", url, re.I):
        return False
    return bool(re.search(r"\.(jpg|jpeg|png|webp|gif|bmp|avif)(?:$|[?#])", url, re.I)) or "zhimg.com" in url


def _looks_like_video(url: str) -> bool:
    if _looks_like_image(url):
        return False
    return bool(re.search(r"\.(mp4|m4v|mov|webm|m3u8)(?:$|[?#])", url, re.I)) or any(
        marker in url for marker in ("video.zhihu.com", "/playback/", "/stream/")
    )


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _fallback(display_name: str, title: str, url: str) -> LinkParseResult:
    return LinkParseResult(
        platform="zhihu",
        display_name=display_name,
        title=title,
        url=url,
    )


register_parser(SPEC)

"""微信视频号：finderFeed / sph 短链，复用咕嘎命令桥和可配置解析接口。"""

from __future__ import annotations

import html
import re
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

DEFAULT_PARSE_API_URL = "https://api.dudunas.top/api/sphshortlink"
PARSE_RESPONSE_MAX_BYTES = 4 * 1024 * 1024

SPH_URL_RE = re.compile(
    r"https?://weixin\.qq\.com/sph/[A-Za-z0-9_\-]+(?:\?[^\s<>\"']*)?",
    flags=re.IGNORECASE,
)
OBJECT_ID_XML_RE = re.compile(
    r"<objectId>\s*(?:<!\[CDATA\[)?\s*(\d+)\s*(?:\]\]>)?\s*</objectId>",
    flags=re.IGNORECASE,
)
OBJECT_NONCE_XML_RE = re.compile(
    r"<objectNonceId>\s*(?:<!\[CDATA\[)?\s*([A-Za-z0-9_\-\.]+)\s*(?:\]\]>)?\s*</objectNonceId>",
    flags=re.IGNORECASE,
)
OBJECT_ID_JSON_RE = re.compile(r'"objectId"\s*:\s*"(\d+)"')
OBJECT_NONCE_JSON_RE = re.compile(r'"objectNonceId"\s*:\s*"([^"]+)"')
OBJECT_ID_LOOSE_RE = re.compile(r"objectId[^0-9]*(\d{10,25})", flags=re.IGNORECASE)
OBJECT_NONCE_LOOSE_RE = re.compile(
    r"objectNonceId[^A-Za-z0-9_\-]*([A-Za-z0-9_\-\.]{10,})",
    flags=re.IGNORECASE,
)
FINDER_FEED_XML_RE = re.compile(r"<finderFeed>(.*?)</finderFeed>", flags=re.S | re.I)
FINDER_MEDIA_URL_XML_RE = re.compile(r"<url>\s*(.*?)\s*</url>", flags=re.S | re.I)
FINDER_COVER_URL_XML_RE = re.compile(r"<coverUrl>\s*(.*?)\s*</coverUrl>", flags=re.S | re.I)
FINDER_THUMB_URL_XML_RE = re.compile(r"<thumbUrl>\s*(.*?)\s*</thumbUrl>", flags=re.S | re.I)
FINDER_DESC_XML_RE = re.compile(r"<desc>\s*(.*?)\s*</desc>", flags=re.S | re.I)
FINDER_NICKNAME_XML_RE = re.compile(r"<nickname>\s*(.*?)\s*</nickname>", flags=re.S | re.I)
FINDER_DURATION_XML_RE = re.compile(r"<videoPlayDuration>\s*([\d.]+)\s*</videoPlayDuration>", flags=re.I)


def extract_sph_url(content: str) -> str:
    text = html.unescape(str(content or ""))
    for match in SPH_URL_RE.finditer(text):
        candidate = match.group(0).rstrip(".,;:!?)]}>'\"")
        parsed = urlsplit(candidate)
        if (
            parsed.scheme.lower() in {"http", "https"}
            and (parsed.hostname or "").lower() == "weixin.qq.com"
            and parsed.path.startswith("/sph/")
        ):
            return candidate
    return ""


def extract_finder_ids(details: Mapping[str, Any] | None, content: str = "") -> tuple[str, str]:
    payload = details if isinstance(details, Mapping) else {}
    appmsg = payload.get("appmsg") if isinstance(payload.get("appmsg"), Mapping) else {}
    feed = appmsg.get("video_channel") if isinstance(appmsg.get("video_channel"), Mapping) else {}
    object_id = _first_text(feed, ("object_id", "objectId"))
    object_nonce_id = _first_text(feed, ("object_nonce_id", "objectNonceId"))

    if not (object_id and object_nonce_id):
        raw = html.unescape(str(payload.get("content_xml") or content or ""))
        if not object_id:
            object_id = _first_match(OBJECT_ID_XML_RE, raw) or _first_match(OBJECT_ID_JSON_RE, raw) or _first_match(OBJECT_ID_LOOSE_RE, raw)
        if not object_nonce_id:
            object_nonce_id = (
                _first_match(OBJECT_NONCE_XML_RE, raw)
                or _first_match(OBJECT_NONCE_JSON_RE, raw)
                or _first_match(OBJECT_NONCE_LOOSE_RE, raw)
            )
    return object_id, object_nonce_id


def extract_finder_media(details: Mapping[str, Any] | None, content: str = "") -> dict[str, Any]:
    """视频号卡片自带 finderFeed 直链，优先直接发送，避免依赖外部解析接口。"""

    payload = details if isinstance(details, Mapping) else {}
    appmsg = payload.get("appmsg") if isinstance(payload.get("appmsg"), Mapping) else {}
    feed = appmsg.get("video_channel") if isinstance(appmsg.get("video_channel"), Mapping) else {}
    raw = html.unescape(str(payload.get("content_xml") or content or ""))
    match = FINDER_FEED_XML_RE.search(raw)
    if match is None:
        return {}
    xml = match.group(1)

    video_url = _xml_value(FINDER_MEDIA_URL_XML_RE, xml)
    if not video_url:
        return {}
    cover_url = _xml_value(FINDER_COVER_URL_XML_RE, xml) or _xml_value(FINDER_THUMB_URL_XML_RE, xml)
    title = str(feed.get("description") or feed.get("nickname") or "").strip()
    author = str(feed.get("nickname") or "").strip()
    if not title:
        title = _xml_value(FINDER_DESC_XML_RE, xml)
    if not author:
        author = _xml_value(FINDER_NICKNAME_XML_RE, xml)
    try:
        duration = float(_first_match(FINDER_DURATION_XML_RE, xml) or 0)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "video_url": video_url,
        "cover_url": cover_url,
        "title": title[:200],
        "author": author[:100],
        "duration": duration,
    }


def _xml_value(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text or "")
    if not match:
        return ""
    value = match.group(1).strip()
    if value.startswith("<![CDATA["):
        value = value[len("<![CDATA[") :]
    if value.endswith("]]>"):
        value = value[:-3]
    return html.unescape(value.strip())


def extract_share_url(payload: Mapping[str, Any] | None) -> str:
    candidates: list[str] = []

    def walk(value: Any, depth: int) -> None:
        if depth > 5:
            return
        if isinstance(value, Mapping):
            for key in ("shareURL", "share_url", "shareUrl", "url"):
                candidate = value.get(key)
                if isinstance(candidate, str) and "weixin.qq.com/sph/" in candidate.lower():
                    candidates.append(candidate)
            for item in value.values():
                walk(item, depth + 1)
        elif isinstance(value, list):
            for item in value:
                walk(item, depth + 1)

    walk(payload, 0)
    for candidate in candidates:
        share_url = extract_sph_url(candidate)
        if share_url:
            return share_url
    return ""


def get_share_url_via_gugatool(
    *,
    tenant_id: int,
    channel_id: int,
    object_id: str,
    object_nonce_id: str,
    timeout_seconds: float,
) -> str:
    if not tenant_id or not channel_id:
        raise LinkParseError("缺少视频号渠道上下文")
    if not object_id:
        raise LinkParseError("视频号消息缺少 objectId")

    from app.core.db import TenantSessionLocal
    from app.core.tenant_context import tenant_scope
    from app.core.tenant_db import open_tenant_session
    from app.models.entities import Channel
    from app.services.guga_agent.bridge import call_command

    with tenant_scope(int(tenant_id)), open_tenant_session(TenantSessionLocal) as db:
        channel = db.get(Channel, int(channel_id))
        if channel is None or str(channel.channel_type or "") != "wechat_gugatool":
            raise LinkParseError("当前渠道不支持视频号换短链")
        try:
            result = call_command(
                channel,
                "get_finder_share_url",
                {"object_id": object_id, "object_nonce_id": object_nonce_id},
                timeout=max(3.0, min(float(timeout_seconds), 20.0)),
                purpose="wechat_channel_share_url",
            )
        except RuntimeError as exc:
            raise LinkParseError("获取视频号分享短链失败") from exc

    share_url = extract_share_url(result)
    if not share_url:
        raise LinkParseError("获取视频号分享短链失败")
    return share_url


def parse_share_url(
    client: PluginHttpClient,
    *,
    api_url: str,
    api_secret: str,
    share_url: str,
    timeout_seconds: float,
) -> Mapping[str, Any]:
    base = str(api_url or "").strip() or DEFAULT_PARSE_API_URL
    parsed = urlsplit(base)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise LinkParseError("视频号解析接口地址无效")

    params = {"url": share_url}
    if api_secret and "dudunas" in base.lower():
        params["AppSecret"] = api_secret
    separator = "&" if "?" in base else "?"
    request_url = f"{base}{separator}{urlencode(params)}"
    try:
        payload = client.get_json(
            request_url,
            total_timeout_seconds=max(3.0, min(float(timeout_seconds), 30.0)),
            max_response_bytes=PARSE_RESPONSE_MAX_BYTES,
        )
    except (PluginHttpError, ValueError) as exc:
        raise LinkParseError("视频号解析接口请求失败") from exc
    if not isinstance(payload, Mapping):
        raise LinkParseError("视频号解析接口返回格式无效")
    return payload


def normalize_parse_result(payload: Mapping[str, Any], share_url: str) -> dict[str, Any]:
    root = payload if isinstance(payload, Mapping) else {}
    data = root.get("data") if isinstance(root.get("data"), Mapping) else root
    nested = data.get("data") if isinstance(data.get("data"), Mapping) else {}

    feed: Mapping[str, Any] = {}
    for candidate in (
        data.get("feedInfo") if isinstance(data, Mapping) else None,
        root.get("feedInfo"),
        nested.get("feedInfo") if isinstance(nested, Mapping) else None,
    ):
        if isinstance(candidate, Mapping):
            feed = candidate
            break

    video_url = _first_text(
        feed,
        ("originVideoUrl", "videoUrl", "video_url", "playUrl", "play_url", "downloadUrl", "download_url"),
    )
    if not video_url:
        for key in ("h264VideoUrl", "h265VideoUrl", "h264_video_url", "h265_video_url"):
            video_url = _first_text(feed, (key,))
            if video_url:
                break
    if not video_url and isinstance(feed.get("video"), Mapping):
        video_url = _first_text(feed["video"], ("url", "video_url", "videoUrl"))
    if not video_url:
        video_url = _first_text(
            data,
            ("video_url", "videoUrl", "playUrl", "play_url", "download_url", "downloadUrl", "url"),
        )
    if not video_url and isinstance(data.get("video"), Mapping):
        video_url = _first_text(data["video"], ("url", "video_url", "videoUrl"))
    if not video_url:
        video_url = _first_text(root, ("video_url", "videoUrl", "playUrl", "download_url", "downloadUrl"))
    if not video_url and isinstance(nested, Mapping):
        video_url = _first_text(nested, ("videoUrl", "video_url", "playUrl", "play_url"))
    if not video_url:
        raise LinkParseError("视频号解析结果没有视频直链")

    cover_url = _first_text(feed, ("coverUrl", "cover_url", "cover", "thumbUrl", "thumb_url"))
    if not cover_url:
        cover_url = _first_text(
            data,
            ("cover_url", "coverUrl", "cover", "thumb", "thumbUrl", "image", "thumbnail"),
        )
    if not cover_url:
        cover_url = _first_text(root, ("cover_url", "coverUrl", "cover", "thumb", "thumbUrl"))

    title = (
        _first_text(feed, ("description", "desc", "title"))
        or _first_text(data, ("title", "desc", "description"))
        or _first_text(root, ("title", "desc"))
    )
    author = (
        _first_text(feed, ("nickname", "author", "userName", "username"))
        or _first_text(data, ("author", "nickname", "user_name"))
        or _first_text(root, ("author", "nickname"))
    )
    return {
        "video_url": _safe_http_url(video_url),
        "cover_url": _optional_http_url(cover_url),
        "title": title[:200],
        "author": author[:100],
        "share_url": share_url,
    }


def match_context(context: Any, config: Mapping[str, Any]) -> bool:
    content = str(_ctx_get(context, "content", "") or "")
    if extract_sph_url(content):
        return True
    normalized = _ctx_get(context, "normalized_event", {}) or {}
    details = normalized.get("details") if isinstance(normalized, Mapping) else {}
    object_id, _ = extract_finder_ids(details, content)
    return bool(object_id) and _channel_type(context) == "wechat_gugatool"


def parse_context(context: Any, config: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    content = str(_ctx_get(context, "content", "") or "")
    normalized = _ctx_get(context, "normalized_event", {}) or {}
    details = normalized.get("details") if isinstance(normalized, Mapping) else {}
    direct = extract_finder_media(details, content)
    if direct:
        object_id, object_nonce_id = extract_finder_ids(details, content)
        card_url = (
            f"https://channels.weixin.qq.com/web/pages/feed?oid={object_id}&nid={object_nonce_id}"
            if object_id and object_nonce_id
            else ""
        )
        return LinkParseResult(
            platform="wechat_channel",
            display_name="微信视频号",
            title=str(direct.get("title") or ""),
            text=str(direct.get("title") or ""),
            author=str(direct.get("author") or ""),
            url=card_url or str(direct["video_url"]),
            media=(
                LinkMedia(
                    kind="video",
                    url=str(direct["video_url"]),
                    cover_url=str(direct.get("cover_url") or ""),
                    duration=float(direct.get("duration") or 0.0),
                    title=str(direct.get("title") or ""),
                    # 非空 headers 让 service 在服务端下载，咕嘎可发送到 100MB。
                    headers={"Referer": "https://channels.weixin.qq.com/"},
                ),
            ),
        )

    share_url = extract_sph_url(content)

    if not share_url:
        object_id, object_nonce_id = extract_finder_ids(details, content)
        if not object_id:
            raise LinkParseError("消息中没有可识别的微信视频号内容")
        if _channel_type(context) != "wechat_gugatool":
            raise LinkParseError("当前渠道无法换取视频号分享短链")
        execution = _ctx_get(context, "execution", None)
        if execution is None:
            raise LinkParseError("缺少视频号渠道上下文")
        share_url = get_share_url_via_gugatool(
            tenant_id=int(getattr(execution, "tenant_id", 0) or 0),
            channel_id=int(getattr(execution, "channel_id", 0) or 0),
            object_id=object_id,
            object_nonce_id=object_nonce_id,
            timeout_seconds=min(10.0, float(config.get("timeout_seconds") or 25)),
        )

    payload = parse_share_url(
        client,
        api_url=str(config.get("wechat_channel_parse_api_url") or DEFAULT_PARSE_API_URL),
        api_secret=str(config.get("wechat_channel_parse_api_secret") or ""),
        share_url=share_url,
        timeout_seconds=float(config.get("timeout_seconds") or 25),
    )
    media = normalize_parse_result(payload, share_url)
    video_url = str(media["video_url"])
    return LinkParseResult(
        platform="wechat_channel",
        display_name="微信视频号",
        title=str(media.get("title") or ""),
        text=str(media.get("title") or ""),
        author=str(media.get("author") or ""),
        url=video_url,
        media=(
            LinkMedia(
                kind="video",
                url=video_url,
                cover_url=str(media.get("cover_url") or ""),
                title=str(media.get("title") or ""),
            ),
        ),
    )


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    """视频号没有统一的 URL 解析入口，走 match_context/parse_context。"""

    raise LinkParseError("请使用视频号卡片或 sph 短链")


def _ctx_get(context: Any, key: str, default: Any = None) -> Any:
    if isinstance(context, Mapping):
        return context.get(key, default)
    return getattr(context, key, default)


def _channel_type(context: Any) -> str:
    value = str(_ctx_get(context, "channel_type", "") or "")
    if value:
        return value
    execution = _ctx_get(context, "execution", None)
    return str(getattr(execution, "channel_type", "") or "")


def _first_text(source: Mapping[str, Any] | None, keys: tuple[str, ...]) -> str:
    if not isinstance(source, Mapping):
        return ""
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    return item.strip()
    return ""


def _first_match(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text or "")
    return match.group(1).strip() if match else ""


def _safe_http_url(value: str) -> str:
    candidate = html.unescape(str(value or "").strip())
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise LinkParseError("视频号视频地址无效")
    return candidate


def _optional_http_url(value: str) -> str:
    try:
        return _safe_http_url(value)
    except LinkParseError:
        return ""


SPEC = ParserSpec(
    code="wechat_channel",
    display_name="微信视频号",
    patterns=(),
    parse=parse,
    match_context=match_context,
    parse_context=parse_context,
)

register_parser(SPEC)

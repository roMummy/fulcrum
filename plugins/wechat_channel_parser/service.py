"""微信视频号解析：短链提取、finderFeed 字段、解析结果归一化和回复构造。"""

from __future__ import annotations

import html
import re
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from app.services.plugin_runtime.replies import link_reply, video_reply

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


class ChannelParseError(ValueError):
    """视频号解析没有取得可用结果；消息只包含简短原因，不含密钥。"""


def extract_sph_url(content: str) -> str:
    """从正文中提取第一条合法的视频号短链，拒绝伪造域名。"""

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


def extract_finder_ids(
    details: Mapping[str, Any] | None,
    content: str = "",
) -> tuple[str, str]:
    """优先读结构化 appmsg.video_channel，再回退到 content_xml / 正文。"""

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


def extract_share_url(payload: Mapping[str, Any] | None) -> str:
    """从 GugaTool 命令结果中递归寻找 shareURL。"""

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
    """通过咕嘎命令桥把 objectId/objectNonceId 换成 sph 短链。"""

    if not tenant_id or not channel_id:
        raise ChannelParseError("缺少视频号渠道上下文")
    if not object_id:
        raise ChannelParseError("视频号消息缺少 objectId")

    # 延迟导入，避免插件加载阶段和咕嘎运行时形成循环依赖。
    from app.core.db import TenantSessionLocal
    from app.core.tenant_context import tenant_scope
    from app.core.tenant_db import open_tenant_session
    from app.models.entities import Channel
    from app.services.guga_agent.bridge import call_command

    with tenant_scope(int(tenant_id)), open_tenant_session(TenantSessionLocal) as db:
        channel = db.get(Channel, int(channel_id))
        if channel is None or str(channel.channel_type or "") != "wechat_gugatool":
            raise ChannelParseError("当前渠道不支持视频号换短链")
        try:
            result = call_command(
                channel,
                "get_finder_share_url",
                {"object_id": object_id, "object_nonce_id": object_nonce_id},
                timeout=max(3.0, min(float(timeout_seconds), 20.0)),
                purpose="wechat_channel_share_url",
            )
        except RuntimeError as exc:
            raise ChannelParseError("获取视频号分享短链失败") from exc

    share_url = extract_share_url(result)
    if not share_url:
        raise ChannelParseError("获取视频号分享短链失败")
    return share_url


def parse_share_url(
    client: PluginHttpClient,
    *,
    api_url: str,
    api_secret: str,
    share_url: str,
    timeout_seconds: float,
) -> Mapping[str, Any]:
    """调用旧 dudunas 或新 parse_sph 接口，返回原始 JSON。"""

    base = str(api_url or "").strip() or DEFAULT_PARSE_API_URL
    parsed = urlsplit(base)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ChannelParseError("视频号解析接口地址无效")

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
        raise ChannelParseError("视频号解析接口请求失败") from exc
    if not isinstance(payload, Mapping):
        raise ChannelParseError("视频号解析接口返回格式无效")
    return payload


def normalize_parse_result(payload: Mapping[str, Any], share_url: str) -> dict[str, Any]:
    """兼容旧 dudunas、新 parse_sph 和常见嵌套字段。"""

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
        raise ChannelParseError("视频号解析结果没有视频直链")

    cover_url = _first_text(feed, ("coverUrl", "cover_url", "cover", "thumbUrl", "thumb_url"))
    if not cover_url:
        cover_url = _first_text(
            data,
            ("cover_url", "coverUrl", "cover", "thumb", "thumbUrl", "image", "thumbnail"),
        )
    if not cover_url:
        cover_url = _first_text(root, ("cover_url", "coverUrl", "cover", "thumb", "thumbUrl"))
    if not cover_url and isinstance(feed.get("images"), list):
        for image in feed["images"]:
            if isinstance(image, Mapping):
                cover_url = _first_text(image, ("url", "url_list", "urlList"))
                if cover_url:
                    break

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
        "video_url": _safe_http_url(video_url, "视频号视频地址无效"),
        "cover_url": _optional_http_url(cover_url),
        "title": title[:200],
        "author": author[:100],
        "share_url": share_url,
    }


def build_replies(
    client: PluginHttpClient,
    media: Mapping[str, Any],
    *,
    send_video: bool,
    max_video_size_mb: int,
    timeout_seconds: float,
) -> list[dict[str, Any]]:
    """构造链接卡片；视频体积可确认且不超限时才追加视频回复。"""

    video_url = str(media.get("video_url") or "").strip()
    title = str(media.get("title") or "").strip()
    author = str(media.get("author") or "").strip()

    card_title = "微信视频号"
    if author:
        card_title += f" - {author}"
    if title:
        card_title += f" | {title[:20]}"
    replies: list[dict[str, Any]] = [
        link_reply(
            url=video_url,
            title=card_title[:120],
            description=title[:300],
            thumb_url=str(media.get("cover_url") or ""),
        )
    ]
    if send_video and _video_size_allowed(client, video_url, max_video_size_mb, timeout_seconds):
        replies.append(video_reply(video_url=video_url))
    return replies


def _video_size_allowed(
    client: PluginHttpClient,
    video_url: str,
    max_video_size_mb: int,
    timeout_seconds: float,
) -> bool:
    """HEAD 能确认 Content-Length 且不超过上限时才发视频；否则只发卡片。"""

    try:
        response = client.request(
            "HEAD",
            video_url,
            total_timeout_seconds=max(3.0, min(float(timeout_seconds), 10.0)),
            max_redirects=2,
        )
    except PluginHttpError:
        return False
    raw_length = response.headers.get("content-length") or response.headers.get("Content-Length")
    if not raw_length:
        return False
    try:
        content_length = int(raw_length)
    except (TypeError, ValueError):
        return False
    if content_length <= 0:
        return False
    return content_length <= max(1, int(max_video_size_mb)) * 1024 * 1024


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


def _safe_http_url(value: str, error: str) -> str:
    candidate = html.unescape(str(value or "").strip())
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ChannelParseError(error)
    return candidate


def _optional_http_url(value: str) -> str:
    try:
        return _safe_http_url(value, "视频号封面地址无效")
    except ChannelParseError:
        return ""

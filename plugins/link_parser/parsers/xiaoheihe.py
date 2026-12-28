"""小黑盒解析：BBS 链接与游戏分享页。公开页面失败时降级为链接卡片。"""

from __future__ import annotations

import base64
import hashlib
import html as html_lib
import json
import os
import random
import re
import time
from typing import Any, Mapping
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

XHH_REFERER = "https://www.xiaoheihe.cn/"
TREE_PATH = "/bbs/app/link/tree"
TREE_URL = f"https://api.xiaoheihe.cn{TREE_PATH}"
# 网页端请求签名：hkey 用字符表混淆，_rnd 用 AES-GCM 包装时间、随机数和路径。
SIGN_CHAR_TABLE = "AB45STUVWZEFGJ6CH01D237IXYPQRKLMN89"
RND16_KEY = base64.b64decode("HFFSTsqmvG3uGxPNXDQW+1VARfqgG4nT6LS1PX7F8NQ=")
RND16_AAD = b"heybox-rnd:v16"
BBS_PATH_RE = re.compile(r"/bbs/link/([0-9A-Za-z]+)", re.I)
GAME_PATH_RE = re.compile(r"/app/topic/game/([a-zA-Z]+)/([0-9A-Za-z]+)", re.I)
NUXT_RE = re.compile(
    r'<script[^>]+id=["\']__NUXT_DATA__["\'][^>]*>(.*?)</script>',
    re.S | re.I,
)
META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.I)
ATTR_RE = re.compile(
    r"""([a-zA-Z_:.-]+)\s*=\s*"([^"]*)"|([a-zA-Z_:.-]+)\s*=\s*'([^']*)'"""
)
IMG_SPLIT_RE = re.compile(r"(<img\b[^>]*>)", re.I)
IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.I)
IMG_SRC_RE = re.compile(r'data-original="([^"]+)"|src="([^"]+)"', re.I)


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", XHH_REFERER)
    headers.setdefault("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    kind, ident, source_url = _classify(url)
    if kind == "bbs":
        try:
            api_client = _api_client(client, context.get("platform_config") or {})
            node = _fetch_link_tree(api_client, ident, headers, timeout)
            if node:
                return _bbs_result(node, {}, source_url)
        except (PluginHttpError, LinkParseError, ValueError, TypeError):
            pass

    page = ""
    try:
        response = client.request(
            "GET",
            source_url,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=8 * 1024 * 1024,
            max_redirects=3,
        )
        if response.status_code < 400:
            page = response.text
    except PluginHttpError:
        page = ""

    if not page:
        return _fallback(kind, ident, source_url)

    og = _meta_tags(page)
    document = _nuxt_document(page)
    try:
        if kind == "game":
            node = _find_dict(document, ("name", "name_en", "steam_appid", "about_the_game", "price"))
            return _game_result(node, og, source_url)
        node = _find_dict(document, ("title", "text", "description", "user", "link_id"))
        return _bbs_result(node, og, source_url)
    except (TypeError, ValueError):
        return _fallback(kind, ident, source_url)


def _classify(url: str) -> tuple[str, str, str]:
    parsed = urlsplit(url or "")
    path = parsed.path or ""
    query = parse_qs(parsed.query)

    if "bbs/link/" in path:
        match = BBS_PATH_RE.search(path)
        if match:
            return "bbs", match.group(1), f"https://www.xiaoheihe.cn/app/bbs/link/{match.group(1)}"
    if "web/share" in path:
        link_id = str((query.get("link_id") or [""])[0]).strip()
        if link_id:
            return "bbs", link_id, f"https://www.xiaoheihe.cn/app/bbs/link/{link_id}"
    if "share_game_detail" in path:
        appid = str((query.get("appid") or [""])[0]).strip()
        game_type = str((query.get("game_type") or ["pc"])[0]).strip() or "pc"
        if appid:
            return "game", appid, f"https://www.xiaoheihe.cn/app/topic/game/{game_type}/{appid}"
    match = GAME_PATH_RE.search(path)
    if match:
        game_type, appid = match.group(1).lower(), match.group(2)
        return "game", appid, f"https://www.xiaoheihe.cn/app/topic/game/{game_type}/{appid}"
    raise LinkParseError("小黑盒链接格式不支持")


def _api_client(client: PluginHttpClient, platform_config: Mapping[str, Any]) -> PluginHttpClient:
    """小黑盒接口风控按服务器 IP 触发，允许平台单独配置已批准代理。"""

    raw = str(platform_config.get("proxy_url") or "").strip()
    if not raw:
        return client
    try:
        from app.services.plugin_runtime.proxy import PluginProxyConfigError, approved_proxy

        endpoint = approved_proxy(raw)
    except (PluginProxyConfigError, ValueError):
        return client
    return PluginHttpClient(proxy=endpoint) if endpoint else client


def _fetch_link_tree(
    client: PluginHttpClient,
    link_id: str,
    headers: Mapping[str, str],
    timeout: float,
) -> Mapping[str, Any]:
    """网页版接口需要 hkey 和 _rnd 签名，缺少任意一个都会返回“非法请求”。"""

    request_headers = dict(headers)
    request_headers.update(
        {
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.xiaoheihe.cn",
        }
    )
    # 风控是概率触发的，换一组签名重试通常就能拿到数据。
    for attempt in range(3):
        params = _signed_params(TREE_PATH)
        params.update(
            {
                "os_type": "web",
                "app": "heybox",
                "client_type": "web",
                "web_version": "2.5",
                "x_client_type": "web",
                "x_app": "heybox_website",
                "heybox_id": "",
                "x_os_type": "Windows",
                "device_info": "Chrome",
                "device_id": "",
                "link_id": link_id,
                "owner_only": "1",
            }
        )
        try:
            response = client.request(
                "GET",
                f"{TREE_URL}?{urlencode(params)}",
                headers=request_headers,
                total_timeout_seconds=timeout,
                max_response_bytes=4 * 1024 * 1024,
                max_redirects=3,
            )
        except PluginHttpError:
            if attempt == 2:
                return {}
            time.sleep(0.6)
            continue
        if response.status_code >= 400:
            return {}
        try:
            payload = response.json()
        except (TypeError, ValueError):
            return {}
        result = payload.get("result") if isinstance(payload, Mapping) else None
        link = result.get("link") if isinstance(result, Mapping) else None
        if isinstance(link, Mapping) and link:
            return link
        if attempt < 2:
            time.sleep(0.6)
    return {}


def _signed_params(path: str) -> dict[str, Any]:
    now = int(time.time())
    nonce = hashlib.md5(f"{now}{random.random()}".encode()).hexdigest().upper()
    normalized = "/" + "/".join(part for part in path.split("/") if part) + "/"
    interleaved = _interleave([_av(str(now + 1), -2), _sv(normalized), _sv(nonce)])[:20]
    digest = hashlib.md5(interleaved.encode()).hexdigest()
    hkey = _av(digest[:5], -4) + str(sum(_mix_columns([ord(ch) for ch in digest[-6:]])) % 100).zfill(2)
    return {
        "version": "999.0.4",
        "hkey": hkey,
        "_time": now,
        "nonce": nonce,
        "_rnd": "16:" + _rnd16(now, nonce, normalized),
    }


def _rnd16(timestamp: int, nonce: str, pathname: str) -> str:
    iv = os.urandom(12)
    plaintext = json.dumps([str(timestamp), nonce, pathname], separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(RND16_KEY).encrypt(iv, plaintext, RND16_AAD)
    return base64.urlsafe_b64encode(iv + ciphertext).decode("ascii").rstrip("=")


def _xtime(value: int) -> int:
    return ((value << 1) ^ 27) & 0xFF if value & 128 else value << 1


def _mul3(value: int) -> int:
    return _xtime(value) ^ value


def _mul6(value: int) -> int:
    return _mul3(_xtime(value))


def _mul12(value: int) -> int:
    return _mul6(_mul3(_xtime(value)))


def _mul14(value: int) -> int:
    return _mul12(value) ^ _mul6(value) ^ _mul3(value)


def _mix_columns(values: list[int]) -> list[int]:
    columns = list(values)
    while len(columns) < 4:
        columns.append(0)
    mixed = [
        _mul14(columns[0]) ^ _mul12(columns[1]) ^ _mul6(columns[2]) ^ _mul3(columns[3]),
        _mul3(columns[0]) ^ _mul14(columns[1]) ^ _mul12(columns[2]) ^ _mul6(columns[3]),
        _mul6(columns[0]) ^ _mul3(columns[1]) ^ _mul14(columns[2]) ^ _mul12(columns[3]),
        _mul12(columns[0]) ^ _mul6(columns[1]) ^ _mul3(columns[2]) ^ _mul14(columns[3]),
    ]
    if len(columns) > 4:
        mixed.extend(columns[4:])
    return mixed


def _av(text: str, cut: int) -> str:
    table = SIGN_CHAR_TABLE[:cut]
    return "".join(table[ord(char) % len(table)] for char in text)


def _sv(text: str) -> str:
    return "".join(SIGN_CHAR_TABLE[ord(char) % len(SIGN_CHAR_TABLE)] for char in text)


def _interleave(parts: list[str]) -> str:
    result: list[str] = []
    max_len = max(len(part) for part in parts)
    for index in range(max_len):
        for part in parts:
            if index < len(part):
                result.append(part[index])
    return "".join(result)


def _bbs_result(node: Mapping[str, Any], og: Mapping[str, str], source_url: str) -> LinkParseResult:
    title = _clean(node.get("title") or og.get("og:title") or "")
    description = _clean(node.get("description") or og.get("og:description") or "")
    body_text, body_images = _body_segments(node.get("text"))
    text = body_text or description

    user = node.get("user") if isinstance(node.get("user"), Mapping) else {}
    author = _clean(user.get("username") or user.get("nickname") or "")
    avatar = str(user.get("avatar") or "").strip()

    images = body_images or ([og["og:image"]] if og.get("og:image") else [])
    media: list[LinkMedia] = []
    video_url = str(node.get("video_url") or "").strip()
    if node.get("has_video") and _playable_video(video_url):
        media.append(
            LinkMedia(
                kind="video",
                url=video_url,
                cover_url=str(node.get("video_thumb") or (images[0] if images else "")),
                duration=float(node.get("video_duration") or 0),
                headers={"Referer": XHH_REFERER},
            )
        )
    media.extend(
        LinkMedia(kind="image", url=image, headers={"Referer": XHH_REFERER}) for image in images
    )

    return LinkParseResult(
        platform="xiaoheihe",
        display_name="小黑盒",
        title=title or "小黑盒动态",
        text=text[:1500],
        author=author,
        avatar_url=avatar,
        url=source_url,
        media=tuple(media),
    )


def _game_result(node: Mapping[str, Any], og: Mapping[str, str], source_url: str) -> LinkParseResult:
    name = _clean(node.get("name") or "")
    name_en = _clean(node.get("name_en") or "")
    title = f"{name}（{name_en}）" if name and name_en else (name or name_en or _clean(og.get("og:title") or ""))
    description = _strip_html(
        str(node.get("about_the_game") or node.get("description") or og.get("og:description") or "")
    )
    images = _game_images(node) or ([og["og:image"]] if og.get("og:image") else [])

    media: list[LinkMedia] = []
    video_url = str(node.get("video_url") or "").strip()
    if _playable_video(video_url):
        media.append(
            LinkMedia(
                kind="video",
                url=video_url,
                cover_url=images[0] if images else "",
                headers={"Referer": XHH_REFERER},
            )
        )
    media.extend(
        LinkMedia(kind="image", url=image, headers={"Referer": XHH_REFERER}) for image in images
    )

    return LinkParseResult(
        platform="xiaoheihe",
        display_name="小黑盒",
        title=title or "小黑盒游戏",
        text=description[:1500],
        url=source_url,
        media=tuple(media),
    )


def _fallback(kind: str, ident: str, source_url: str) -> LinkParseResult:
    title = f"小黑盒游戏 {ident}" if kind == "game" else f"小黑盒动态 {ident}"
    return LinkParseResult(
        platform="xiaoheihe",
        display_name="小黑盒",
        title=title,
        url=source_url,
    )


def _playable_video(url: str) -> bool:
    return url.startswith(("http://", "https://")) and ".m3u8" not in url.lower()


def _meta_tags(page: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for tag in META_TAG_RE.findall(page or ""):
        attrs: dict[str, str] = {}
        for match in ATTR_RE.finditer(tag):
            key = (match.group(1) or match.group(3) or "").lower()
            value = match.group(2) if match.group(1) else match.group(4)
            if key:
                attrs[key] = html_lib.unescape(value or "")
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key and attrs.get("content"):
            tags.setdefault(key, attrs["content"])
    return tags


def _nuxt_document(page: str) -> Any:
    match = NUXT_RE.search(page or "")
    if not match:
        return None
    try:
        payload = json.loads(match.group(1).strip())
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, list) or not payload:
        return None
    return _devalue_resolve(payload)


def _devalue_resolve(payload: list[Any]) -> Any:
    """还原 Nuxt 的 devalue 索引数组，遇到循环引用时返回 None。"""

    total = len(payload)
    memo: dict[int, Any] = {}
    resolving: set[int] = set()

    def resolve(value: Any) -> Any:
        if isinstance(value, int) and 0 <= value < total:
            return resolve_index(value)
        if isinstance(value, list):
            if len(value) == 2 and isinstance(value[0], str) and value[0] in {
                "ShallowReactive",
                "Reactive",
                "Ref",
                "ShallowRef",
                "Readonly",
                "ShallowReadonly",
            }:
                return resolve(value[1])
            return [resolve(item) for item in value]
        if isinstance(value, Mapping):
            return {key: resolve(item) for key, item in value.items()}
        return value

    def resolve_index(index: int) -> Any:
        if index in memo:
            return memo[index]
        if index in resolving:
            return None
        resolving.add(index)
        memo[index] = None
        memo[index] = resolve(payload[index])
        resolving.discard(index)
        return memo[index]

    return resolve(0)


def _find_dict(document: Any, keys: tuple[str, ...]) -> Mapping[str, Any]:
    best: Mapping[str, Any] = {}
    best_score = 1
    stack: list[Any] = [document]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            score = sum(1 for key in keys if key in current)
            if score > best_score:
                best, best_score = current, score
            stack.extend(value for value in current.values() if isinstance(value, (Mapping, list)))
        elif isinstance(current, list):
            stack.extend(value for value in current if isinstance(value, (Mapping, list)))
    return best


def _body_segments(raw_text: Any) -> tuple[str, list[str]]:
    if not isinstance(raw_text, str) or not raw_text.strip():
        return "", []
    try:
        blocks = json.loads(raw_text)
    except (TypeError, ValueError):
        return _strip_html(raw_text)[:1500], []
    if not isinstance(blocks, list):
        return _strip_html(raw_text)[:1500], []

    texts: list[str] = []
    images: list[str] = []
    for block in blocks:
        if not isinstance(block, Mapping):
            continue
        if block.get("type") == "img":
            image = _image_url(block.get("url"))
            if image:
                images.append(image)
            continue
        block_html = block.get("text")
        if not isinstance(block_html, str):
            continue
        for part in IMG_SPLIT_RE.split(block_html):
            if not part:
                continue
            if IMG_TAG_RE.fullmatch(part):
                match = IMG_SRC_RE.search(part)
                if match:
                    image = _image_url(match.group(1) or match.group(2))
                    if image:
                        images.append(image)
            else:
                text = _strip_html(part)
                if text:
                    texts.append(text)

    return "\n\n".join(texts)[:1500], _dedupe(images)


def _game_images(node: Mapping[str, Any]) -> list[str]:
    images: list[str] = []
    for key in ("screenshots", "screenshot_list", "images", "image_list"):
        value = node.get(key)
        if isinstance(value, list):
            for item in value:
                if isinstance(item, Mapping):
                    for nested_key in ("url", "image", "img", "src"):
                        image = _image_url(item.get(nested_key))
                        if image:
                            images.append(image)
                else:
                    image = _image_url(item)
                    if image:
                        images.append(image)
    for key in ("header_img", "cover", "cover_img", "poster"):
        image = _image_url(node.get(key))
        if image:
            images.append(image)
    return _dedupe(images)


def _image_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    url = html_lib.unescape(value).strip()
    return url if url.startswith(("http://", "https://")) else ""


def _dedupe(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))


def _strip_html(text: str) -> str:
    value = re.sub(r"(?is)<script[^>]*>.*?</script>", "", text or "")
    value = re.sub(r"(?is)<style[^>]*>.*?</style>", "", value)
    value = re.sub(r"(?i)<br\s*/?>", "\n", value)
    value = re.sub(r"(?i)</p\s*>", "\n\n", value)
    value = re.sub(r"(?i)<img[^>]*>", "", value)
    value = re.sub(r"<[^>]+>", "", value)
    value = html_lib.unescape(value).replace("\xa0", " ")
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def _clean(value: Any) -> str:
    return _strip_html(str(value or "")).replace("\n", " ").strip()


SPEC = ParserSpec(
    code="xiaoheihe",
    display_name="小黑盒",
    patterns=(
        re.compile(r"https?://(?:www\.)?xiaoheihe\.cn/app/bbs/link/", re.I),
        re.compile(r"https?://api\.xiaoheihe\.cn/v3/bbs/app/api/web/share", re.I),
        re.compile(r"https?://api\.xiaoheihe\.cn/game/share_game_detail", re.I),
        re.compile(r"https?://(?:www\.)?xiaoheihe\.cn/app/topic/game/", re.I),
    ),
    parse=parse,
    referer=XHH_REFERER,
)

register_parser(SPEC)

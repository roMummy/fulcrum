"""多平台链接解析的共享注册表、HTTP 辅助和回复构造。"""

from __future__ import annotations

import base64
import html
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from app.services.plugin_runtime.http_client import (
    PluginHttpClient,
    PluginHttpError,
    PluginHttpResponseTooLarge,
)
from app.services.plugin_runtime.replies import (
    PluginReplyError,
    file_reply,
    image_reply,
    link_reply,
    text_reply,
    video_reply,
)
from plugins.link_parser.models import LinkMedia, LinkParseResult

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
DEFAULT_MAX_IMAGE_MB = 8
DEFAULT_MAX_VIDEO_MB = 30
MAX_VIDEO_DOWNLOAD_MB = 40
# 咕嘎渠道走手机端领取 base64，支持到 100MB；其他渠道保持原有 40MB 上限。
GUGATOOL_MAX_VIDEO_MB = 100
# 手机端实测 28MB base64 会卡死，超过这个大小的视频先转码再发。
GUGATOOL_SAFE_VIDEO_MB = 14
# 插件 HTTP 客户端单次响应上限是 32MB，更大的视频需要按 Range 分段下载。
PLUGIN_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
VIDEO_RANGE_CHUNK_BYTES = 8 * 1024 * 1024
# 转码前先把源文件拉到本地；超过体积或时间预算就放弃，避免拖垮插件执行。
MAX_TRANSCODE_SOURCE_BYTES = 600 * 1024 * 1024
TRANSCODE_DOWNLOAD_SECONDS = 300
MAX_IMAGES = 9
MAX_TEXT_CHARS = 1500

URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]+", re.IGNORECASE)

PARSER_REGISTRY: list["ParserSpec"] = []


class LinkParseError(ValueError):
    """平台解析失败；只携带简短原因，不含 Cookie 或密钥。"""


@dataclass(frozen=True)
class ParserSpec:
    code: str
    display_name: str
    patterns: tuple[re.Pattern[str], ...]
    parse: Callable[[str, Mapping[str, Any], PluginHttpClient], LinkParseResult]
    referer: str = ""
    # 没有 URL 的消息（例如微信视频号 finderFeed）由上下文匹配器识别。
    match_context: Callable[[Any, Mapping[str, Any]], bool] | None = None
    parse_context: Callable[[Any, Mapping[str, Any], PluginHttpClient], LinkParseResult] | None = None


def register_parser(spec: ParserSpec) -> None:
    PARSER_REGISTRY.append(spec)


def find_url(content: str) -> str:
    """提取正文中的第一条 http/https 链接。"""

    for match in URL_RE.finditer(html.unescape(str(content or ""))):
        candidate = match.group(0).rstrip(".,;:!?)]}>'\"")
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() in {"http", "https"} and parsed.hostname:
            return candidate
    return ""


def find_supported_url(content: str) -> str:
    """返回第一条有对应解析器的链接，跳过不支持的链接。"""

    for match in URL_RE.finditer(html.unescape(str(content or ""))):
        candidate = match.group(0).rstrip(".,;:!?)]}>'\"")
        parsed = urlsplit(candidate)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            continue
        if match_parser(candidate) is not None:
            return candidate
    return ""


def match_parser(url: str) -> ParserSpec | None:
    for spec in PARSER_REGISTRY:
        if any(pattern.search(url) for pattern in spec.patterns):
            return spec
    return None


def match_context_parser(context: Any, config: Mapping[str, Any]) -> ParserSpec | None:
    """匹配没有显式 URL 的上下文（finderFeed、卡片消息等）。"""

    enabled = enabled_platforms(config)
    for spec in PARSER_REGISTRY:
        if spec.code not in enabled or spec.match_context is None:
            continue
        if spec.match_context(context, config):
            return spec
    return None


def enabled_platforms(config: Mapping[str, Any]) -> tuple[str, ...]:
    """优先读每平台开关；保留旧的 enabled_platforms 列表兼容。"""

    switched: list[str] = []
    has_switch = False
    for spec in PARSER_REGISTRY:
        key = f"enable_{spec.code}"
        if key not in config:
            continue
        has_switch = True
        if _as_bool(config.get(key), default=True):
            switched.append(spec.code)
    if has_switch:
        return tuple(switched)

    raw = config.get("enabled_platforms")
    if isinstance(raw, (list, tuple)):
        values = tuple(str(item).strip() for item in raw if str(item).strip())
        if values:
            return values
    return tuple(spec.code for spec in PARSER_REGISTRY)


def parse_url(url: str, config: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    spec = match_parser(url)
    if spec is None:
        raise LinkParseError("暂不支持这个链接")
    if spec.code not in enabled_platforms(config):
        raise LinkParseError(f"{spec.display_name}解析未启用")
    platform_config = _platform_config(config, spec.code)
    headers = build_headers(spec, platform_config, config)
    return spec.parse(url, {"headers": headers, "platform_config": platform_config, "config": config}, client)


def build_headers(
    spec: ParserSpec,
    platform_config: Mapping[str, Any],
    config: Mapping[str, Any],
) -> dict[str, str]:
    user_agent = str(config.get("user_agent") or DEFAULT_USER_AGENT).strip()
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    referer = str(platform_config.get("referer") or spec.referer or "").strip()
    if referer:
        headers["Referer"] = referer
    cookies = str(platform_config.get("cookies") or "").strip()
    if cookies:
        normalized = _normalize_cookie_header(cookies)
        if normalized:
            headers["Cookie"] = normalized
    return headers


def build_replies(
    client: PluginHttpClient,
    result: LinkParseResult,
    config: Mapping[str, Any],
    channel_type: str = "",
) -> list[dict[str, Any]]:
    """把统一结果转换成 Fulcrum 回复；失败媒体会降级为卡片。"""

    replies: list[dict[str, Any]] = []
    timeout = _bounded_float(config.get("timeout_seconds"), 20.0, 3.0, 55.0)
    user_agent = str(config.get("user_agent") or DEFAULT_USER_AGENT).strip()

    if _as_bool(config.get("send_text"), default=True):
        summary = _summary_text(result)
        if summary:
            replies.append(text_reply(summary))

    if _as_bool(config.get("send_link_card"), default=True) and result.url:
        thumb_url = next(
            (
                media.cover_url
                for media in result.media
                if media.cover_url and _is_http_url(media.cover_url)
            ),
            "",
        )
        title = " | ".join(part for part in (result.display_name, result.title) if part)[:200]
        try:
            replies.append(
                link_reply(
                    url=result.url,
                    title=title or result.url,
                    description=result.text[:1000],
                    thumb_url=thumb_url,
                )
            )
        except PluginReplyError:
            pass

    send_video = _as_bool(config.get("send_video"), default=True)
    max_images = _bounded_int(config.get("max_images"), MAX_IMAGES, 1, 20)
    max_image_bytes = _bounded_int(config.get("max_image_size_mb"), DEFAULT_MAX_IMAGE_MB, 1, 30) * 1024 * 1024
    video_cap_mb = MAX_VIDEO_DOWNLOAD_MB
    if str(channel_type or "").strip().lower() == "wechat_gugatool":
        video_cap_mb = GUGATOOL_MAX_VIDEO_MB
    max_video_mb = min(
        _bounded_int(config.get("max_video_size_mb"), DEFAULT_MAX_VIDEO_MB, 1, 100),
        video_cap_mb,
    )
    # 超过手机端可靠接收大小的视频先转码，避免命令卡死导致只收到文字。
    send_video_mb = max_video_mb
    if str(channel_type or "").strip().lower() == "wechat_gugatool":
        send_video_mb = min(send_video_mb, GUGATOOL_SAFE_VIDEO_MB)
    force_download_video = _as_bool(config.get("force_download_video"), default=False)

    seen: set[tuple[str, str]] = set()
    image_count = 0
    for media in result.media:
        if not media.url or not _is_http_url(media.url):
            continue
        key = (media.kind, media.url)
        if key in seen:
            continue
        seen.add(key)
        try:
            if media.kind == "image":
                if image_count >= max_images:
                    continue
                body = _download(client, media, timeout, max_image_bytes, user_agent)
                if body:
                    replies.append(image_reply(base64_data=base64.b64encode(body).decode("ascii")))
                    image_count += 1
            elif media.kind == "video" and send_video:
                if media.headers or force_download_video:
                    body = _load_video(client, media, timeout, send_video_mb * 1024 * 1024, user_agent)
                    if not body:
                        # 视频过大或转码失败时至少把封面发出去，避免整条消息只剩链接。
                        cover = _download_cover(client, media, timeout, max_image_bytes, user_agent)
                        if cover:
                            replies.append(image_reply(base64_data=base64.b64encode(cover).decode("ascii")))
                        continue
                    cover = _download_cover(client, media, timeout, max_image_bytes, user_agent)
                    kwargs: dict[str, Any] = {"video_base64": base64.b64encode(body).decode("ascii")}
                    if cover:
                        kwargs["cover_base64"] = base64.b64encode(cover).decode("ascii")
                    if media.duration:
                        kwargs["play_length"] = int(media.duration)
                    replies.append(video_reply(**kwargs))
                else:
                    replies.append(video_reply(video_url=media.url))
            elif media.kind == "audio":
                replies.append(file_reply(file_name=media.file_name or "audio.mp3", file_url=media.url))
            elif media.kind == "file":
                replies.append(file_reply(file_name=media.file_name or "file.bin", file_url=media.url))
        except (PluginHttpError, PluginReplyError, ValueError):
            continue

    if not replies:
        fallback = result.url or result.text or result.title or "链接解析失败"
        replies.append(text_reply(fallback[:MAX_TEXT_CHARS]))
    return replies


def _summary_text(result: LinkParseResult) -> str:
    parts = [result.display_name]
    if result.author:
        parts.append(f"@{result.author}")
    if result.title:
        parts.append(result.title)
    if result.text and result.text.strip() and result.text.strip() != result.title.strip():
        parts.append(result.text.strip())
    if result.extra_text:
        parts.append(result.extra_text)
    return "\n".join(parts)[:MAX_TEXT_CHARS]


class _VideoTooLarge(PluginHttpError):
    """源视频超过当前渠道上限，跳过视频并降级为封面图。"""


def _load_video(
    client: PluginHttpClient,
    media: LinkMedia,
    timeout: float,
    max_bytes: int,
    default_user_agent: str = "",
) -> bytes:
    """按渠道上限加载视频；源文件超限时用 ffmpeg 转码到可发送大小。"""

    limit = max(1, int(max_bytes))
    if limit <= PLUGIN_MAX_RESPONSE_BYTES:
        try:
            return _download(client, media, timeout, limit, default_user_agent)
        except PluginHttpResponseTooLarge:
            return _transcode_video(client, media, limit, default_user_agent)

    total = _remote_total_bytes(client, media, timeout, default_user_agent)
    if total > limit:
        return _transcode_video(client, media, limit, default_user_agent)
    try:
        return _download(client, media, timeout, limit, default_user_agent)
    except (_VideoTooLarge, PluginHttpResponseTooLarge):
        return _transcode_video(client, media, limit, default_user_agent)


def _transcode_video(
    client: PluginHttpClient,
    media: LinkMedia,
    max_bytes: int,
    default_user_agent: str = "",
) -> bytes:
    """把超限视频压成 480P H.264；失败返回空字节，由调用方降级为封面图。"""

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return b""
    with tempfile.TemporaryDirectory(prefix="link_parser_video_") as tmp_dir:
        source = Path(tmp_dir) / "source.mp4"
        # ffmpeg 自带的 HTTP 读取很慢，先用插件客户端把源文件拉到本地。
        if not _download_to_file(client, media, source, MAX_TRANSCODE_SOURCE_BYTES, default_user_agent):
            return b""
        duration = _probe_duration(source) or float(media.duration or 0)
        if duration > 0:
            # 目标约为上限的 75%，给容器开销留余量。
            target_bps = max_bytes * 8 * 0.75 / duration
            video_kbps = max(150, min(2000, int((target_bps - 64000) / 1000)))
            rate_args = [
                "-b:v",
                f"{video_kbps}k",
                "-maxrate",
                f"{video_kbps}k",
                "-bufsize",
                f"{video_kbps * 2}k",
            ]
        else:
            rate_args = ["-crf", "30", "-maxrate", "900k", "-bufsize", "1800k"]

        output = Path(tmp_dir) / "out.mp4"
        command = [
            ffmpeg,
            "-y",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-sn",
            "-vf",
            "scale='min(854,iw)':-2",
            "-r",
            "30",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-threads",
            "2",
            *rate_args,
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            "-movflags",
            "+faststart",
            str(output),
        ]
        try:
            subprocess.run(
                command,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=120,
            )
        except (OSError, subprocess.TimeoutExpired):
            return b""
        try:
            body = output.read_bytes()
        except OSError:
            return b""
    return body if 0 < len(body) <= max_bytes else b""


def _download_to_file(
    client: PluginHttpClient,
    media: LinkMedia,
    path: Path,
    max_bytes: int,
    default_user_agent: str = "",
) -> int:
    """按 Range 分块把视频写到本地文件；超过时间或体积预算返回 0。"""

    headers = dict(media.headers or {})
    if default_user_agent:
        headers.setdefault("User-Agent", default_user_agent)
    total = _remote_total_bytes(client, media, 20, default_user_agent)
    if total > max_bytes:
        return 0
    deadline = time.monotonic() + TRANSCODE_DOWNLOAD_SECONDS
    chunk_bytes = VIDEO_RANGE_CHUNK_BYTES
    if total <= 0:
        return _download_to_file_sequential(client, media, path, headers, max_bytes, deadline, chunk_bytes)

    ranges = [(start, min(start + chunk_bytes, total) - 1) for start in range(0, total, chunk_bytes)]

    def fetch(item: tuple[int, int]) -> int:
        start, end = item
        expected = end - start + 1
        # CDN 在并发下会偶发超时，单块重试通常就能补齐。
        for _ in range(3):
            if time.monotonic() > deadline:
                return 0
            try:
                response = client.request(
                    "GET",
                    media.url,
                    headers={**headers, "Range": f"bytes={start}-{end}"},
                    total_timeout_seconds=45,
                    max_response_bytes=expected + 1,
                    max_redirects=3,
                )
            except PluginHttpError:
                response = None
            if response is not None and response.status_code == 206 and len(response.body) == expected:
                try:
                    with path.open("r+b") as handle:
                        handle.seek(start)
                        handle.write(response.body)
                except OSError:
                    return 0
                return expected
            time.sleep(0.5)
        return 0

    try:
        path.write_bytes(b"")
        with path.open("r+b") as handle:
            handle.truncate(total)
        with ThreadPoolExecutor(max_workers=2) as pool:
            sizes = list(pool.map(fetch, ranges))
    except OSError:
        return 0
    if not sizes or any(size <= 0 for size in sizes):
        return 0
    return sum(sizes)


def _download_to_file_sequential(
    client: PluginHttpClient,
    media: LinkMedia,
    path: Path,
    headers: Mapping[str, str],
    max_bytes: int,
    deadline: float,
    chunk_bytes: int,
) -> int:
    written = 0
    try:
        with path.open("wb") as handle:
            while written < max_bytes:
                if time.monotonic() > deadline:
                    return 0
                end = written + chunk_bytes - 1
                response = client.request(
                    "GET",
                    media.url,
                    headers={**headers, "Range": f"bytes={written}-{end}"},
                    total_timeout_seconds=30,
                    max_response_bytes=chunk_bytes + 1,
                    max_redirects=3,
                )
                if response.status_code == 416:
                    break
                if response.status_code not in {200, 206} or not response.body:
                    return 0
                handle.write(response.body)
                written += len(response.body)
                if response.status_code == 200 or len(response.body) < chunk_bytes:
                    break
    except (OSError, PluginHttpError):
        return 0
    return written


def _probe_duration(path: Path) -> float:
    """用 ffprobe 读取本地视频时长；失败返回 0，改用固定码率转码。"""

    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    command = [
        ffprobe,
        "-v",
        "error",
        "-show_entries",
        "format=duration",
        "-of",
        "default=nw=1:nk=1",
        str(path),
    ]
    try:
        completed = subprocess.run(
            command,
            check=False,
            capture_output=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0.0
    try:
        return float(completed.stdout.decode("utf-8", "replace").strip() or 0)
    except (TypeError, ValueError):
        return 0.0


def _remote_total_bytes(
    client: PluginHttpClient,
    media: LinkMedia,
    timeout: float,
    default_user_agent: str = "",
) -> int:
    """用 Range 探测源文件总大小；探测失败返回 0，交给下载阶段兜底。"""

    headers = dict(media.headers or {})
    if default_user_agent:
        headers.setdefault("User-Agent", default_user_agent)
    headers["Range"] = "bytes=0-0"
    try:
        response = client.request(
            "GET",
            media.url,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=2,
            max_redirects=3,
        )
    except PluginHttpError:
        return 0
    match = re.search(r"/\s*(\d+)\s*$", str(response.headers.get("content-range") or ""))
    if match:
        return int(match.group(1))
    if response.status_code == 200:
        try:
            return int(response.headers.get("content-length") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _download(
    client: PluginHttpClient,
    media: LinkMedia,
    timeout: float,
    max_bytes: int,
    default_user_agent: str = "",
) -> bytes:
    headers = dict(media.headers or {})
    if default_user_agent:
        headers.setdefault("User-Agent", default_user_agent)
    limit = max(1, int(max_bytes))
    if limit <= PLUGIN_MAX_RESPONSE_BYTES:
        response = client.request(
            "GET",
            media.url,
            headers=headers,
            total_timeout_seconds=timeout,
            max_response_bytes=limit,
            max_redirects=3,
        )
        if response.status_code >= 400 or not response.body:
            return b""
        return response.body
    return _download_ranges(client, media.url, headers, timeout, limit)


def _download_ranges(
    client: PluginHttpClient,
    url: str,
    headers: Mapping[str, str],
    timeout: float,
    max_bytes: int,
) -> bytes:
    """超过单次响应上限的视频按 Range 分段拉取，避免被 32MB 保护截断。"""

    chunks: list[bytes] = []
    total = 0
    chunk_bytes = max(1, min(VIDEO_RANGE_CHUNK_BYTES, max_bytes))
    chunk_timeout = max(float(timeout), 60.0)
    while total < max_bytes:
        want = min(chunk_bytes, max_bytes - total)
        ranged_headers = dict(headers)
        ranged_headers["Range"] = f"bytes={total}-{total + want - 1}"
        response = client.request(
            "GET",
            url,
            headers=ranged_headers,
            total_timeout_seconds=chunk_timeout,
            max_response_bytes=want,
            max_redirects=3,
        )
        if response.status_code == 416:
            break
        if response.status_code not in {200, 206} or not response.body:
            return b""
        match = re.search(r"/\s*(\d+)\s*$", str(response.headers.get("content-range") or ""))
        if match and int(match.group(1)) > max_bytes:
            raise _VideoTooLarge("视频超过渠道上限")
        chunks.append(response.body)
        total += len(response.body)
        if response.status_code == 200:
            # 服务端忽略 Range 时只会返回完整文件；超过单次上限会在客户端被拒绝。
            break
        if len(response.body) < want:
            break
    return b"".join(chunks)


def _download_cover(
    client: PluginHttpClient,
    media: LinkMedia,
    timeout: float,
    max_bytes: int,
    default_user_agent: str = "",
) -> bytes:
    if not media.cover_url or not _is_http_url(media.cover_url):
        return b""
    headers = dict(media.headers or {})
    if default_user_agent:
        headers.setdefault("User-Agent", default_user_agent)
    try:
        response = client.request(
            "GET",
            media.cover_url,
            headers=headers,
            total_timeout_seconds=min(timeout, 10.0),
            max_response_bytes=max(1, int(max_bytes)),
            max_redirects=3,
        )
        return response.body if response.status_code < 400 else b""
    except PluginHttpError:
        return b""


def _normalize_cookie_header(cookies: str) -> str:
    text = str(cookies or "").strip()
    if not text:
        return ""
    if "\t" in text and "\n" in text:
        pairs: list[str] = []
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) == 7 and parts[5]:
                pairs.append(f"{parts[5]}={parts[6]}")
        return "; ".join(pairs)
    return text.replace("\r", "").replace("\n", " ")


def _platform_config(config: Mapping[str, Any], code: str) -> dict[str, Any]:
    nested = config.get(code)
    if isinstance(nested, Mapping):
        return dict(nested)
    prefix = f"{code}_"
    return {str(key)[len(prefix):]: value for key, value in config.items() if str(key).startswith(prefix)}


def _is_http_url(value: str) -> bool:
    parsed = urlsplit(str(value or "").strip())
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.hostname)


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


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        normalized = default
    return max(minimum, min(normalized, maximum))


def _bounded_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    try:
        normalized = float(value)
    except (TypeError, ValueError):
        normalized = default
    return max(minimum, min(normalized, maximum))

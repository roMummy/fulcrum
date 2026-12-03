"""网易云音乐解析：短链、歌曲页、outer 直链和 music.126.net 直链。"""

from __future__ import annotations

import re
from typing import Any, Mapping

from app.services.plugin_runtime.http_client import PluginHttpClient, PluginHttpError
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.service import LinkParseError, ParserSpec, register_parser

NCM_REFERER = "https://music.163.com/"
SHORT_LINK_RE = re.compile(r"https?://163cn\.tv/", re.I)
OUTER_LINK_RE = re.compile(r"https?://music\.163\.com/song/media/outer/url", re.I)
DIRECT_MP3_RE = re.compile(r"https?://[^/\s]*music\.126\.net/.*\.mp3(?:[?#].*)?$", re.I)
SONG_ID_RE = re.compile(r"[?&#]id=(\d+)")


def parse(url: str, context: Mapping[str, Any], client: PluginHttpClient) -> LinkParseResult:
    headers = dict(context.get("headers") or {})
    headers.setdefault("Referer", NCM_REFERER)
    headers.setdefault("Accept", "application/json, text/plain, */*")
    timeout = float(context.get("config", {}).get("timeout_seconds") or 20)

    target = url
    if SHORT_LINK_RE.match(url):
        try:
            target = client.request(
                "GET",
                url,
                headers=headers,
                total_timeout_seconds=timeout,
                max_response_bytes=1024 * 1024,
                max_redirects=5,
            ).url
        except PluginHttpError as exc:
            raise LinkParseError("网易云短链展开失败") from exc

    if OUTER_LINK_RE.match(target):
        return _direct_result(target, "网易云音乐（私人直链）")

    if DIRECT_MP3_RE.match(target):
        return _direct_result(target, "网易云音乐")

    song_id = _song_id(target)
    if not song_id:
        raise LinkParseError("网易云链接缺少歌曲编号")
    return _parse_song(song_id, url, headers, timeout, client)


def _parse_song(
    song_id: str,
    source_url: str,
    headers: Mapping[str, str],
    timeout: float,
    client: PluginHttpClient,
) -> LinkParseResult:
    detail = _get_json(
        client,
        f"https://music.163.com/api/song/detail/?id={song_id}&ids=[{song_id}]",
        headers,
        timeout,
    )
    songs = detail.get("songs") if isinstance(detail, Mapping) else None
    song = songs[0] if isinstance(songs, list) and songs and isinstance(songs[0], Mapping) else None
    if not song:
        raise LinkParseError("网易云歌曲不存在或接口受限")

    title = str(song.get("name") or "").strip()
    aliases = song.get("alias") if isinstance(song.get("alias"), list) else []
    subtitle = str(aliases[0]).strip() if aliases else ""
    album = song.get("album") if isinstance(song.get("album"), Mapping) else {}
    album_name = str(album.get("name") or "").strip()
    cover_url = str(album.get("picUrl") or "").strip()
    if cover_url and "?" not in cover_url:
        cover_url = f"{cover_url}?param=640y640"

    artists = song.get("artists") if isinstance(song.get("artists"), list) else []
    author = " / ".join(str(item.get("name") or "").strip() for item in artists if isinstance(item, Mapping))
    avatar = str(artists[0].get("img1v1Url") or "").strip() if artists and isinstance(artists[0], Mapping) else ""
    duration = _seconds(song.get("duration"))

    display_title = f"{title}（{subtitle}）" if title and subtitle else (title or "网易云音乐")

    audio_url = ""
    try:
        play = _get_json(
            client,
            f"https://music.163.com/api/song/enhance/player/url?ids=[{song_id}]&br=320000",
            headers,
            timeout,
        )
        data = play.get("data") if isinstance(play, Mapping) else None
        if isinstance(data, list) and data and isinstance(data[0], Mapping):
            audio_url = str(data[0].get("url") or "").strip()
    except (LinkParseError, PluginHttpError, ValueError):
        audio_url = ""

    media: tuple[LinkMedia, ...] = ()
    if audio_url:
        media = (
            LinkMedia(
                kind="audio",
                url=audio_url,
                cover_url=cover_url,
                duration=duration,
                file_name=_audio_name(display_title),
                headers={"Referer": NCM_REFERER},
            ),
        )

    return LinkParseResult(
        platform="ncm",
        display_name="网易云音乐",
        title=display_title,
        text=f"专辑：{album_name}" if album_name else "",
        author=author,
        avatar_url=avatar,
        url=f"https://music.163.com/#/song?id={song_id}",
        media=media,
    )


def _direct_result(target: str, title: str) -> LinkParseResult:
    return LinkParseResult(
        platform="ncm",
        display_name="网易云音乐",
        title=title,
        text="直链音频",
        url=target,
        media=(LinkMedia(kind="audio", url=target, file_name=_audio_name(title)),),
    )


def _get_json(
    client: PluginHttpClient,
    url: str,
    headers: Mapping[str, str],
    timeout: float,
) -> dict[str, Any]:
    try:
        payload = client.get_json(
            url,
            headers=dict(headers),
            total_timeout_seconds=timeout,
            max_response_bytes=4 * 1024 * 1024,
        )
    except (PluginHttpError, ValueError) as exc:
        raise LinkParseError("网易云接口请求失败") from exc
    return payload if isinstance(payload, dict) else {}


def _song_id(url: str) -> str:
    match = SONG_ID_RE.search(url or "")
    return match.group(1) if match else ""


def _seconds(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number / 1000 if number > 1000 else number


def _audio_name(title: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]+', " ", title or "").strip()
    name = re.sub(r"\s+", " ", name)[:100].strip() or "audio"
    return f"{name}.mp3"


SPEC = ParserSpec(
    code="ncm",
    display_name="网易云音乐",
    patterns=(
        re.compile(r"https?://163cn\.tv/", re.I),
        re.compile(r"https?://y\.music\.163\.com/m/song", re.I),
        re.compile(r"https?://music\.163\.com/(?:#/)?song", re.I),
        re.compile(r"https?://music\.163\.com/song/media/outer/url", re.I),
        re.compile(r"https?://[^/\s]*music\.126\.net/.*\.mp3", re.I),
    ),
    parse=parse,
    referer=NCM_REFERER,
)

register_parser(SPEC)

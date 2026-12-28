from __future__ import annotations

import json

from plugins.link_parser.parsers import acfun, ncm, tiktok, xiaoheihe  # noqa: F401  触发注册
from plugins.link_parser.service import match_parser


class FakeResponse:
    def __init__(self, *, body: bytes = b"", url: str = "", status_code: int = 200) -> None:
        self.body = body
        self.url = url
        self.status_code = status_code
        self.headers = {"content-type": "text/html; charset=utf-8"}

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


class FakeClient:
    def __init__(self, *, json_payloads=None, responses=None) -> None:
        self.json_payloads = json_payloads or {}
        self.responses = responses or {}
        self.requests: list[str] = []

    def get_json(self, url: str, **kwargs):
        for marker, payload in self.json_payloads.items():
            if marker in url:
                return payload
        raise AssertionError(f"unexpected json url: {url}")

    def request(self, method: str, url: str, **kwargs):
        self.requests.append(url)
        for marker, response in self.responses.items():
            if marker in url:
                return response
        return FakeResponse(body=b"media-bytes", url=url)


def _context() -> dict:
    return {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10}}


def test_parser_url_matching() -> None:
    assert match_parser("https://www.acfun.cn/v/ac12345").code == "acfun"
    assert match_parser("https://m.acfun.cn/v/ac67890").code == "acfun"
    assert match_parser("https://music.163.com/#/song?id=123").code == "ncm"
    assert match_parser("https://y.music.163.com/m/song?id=123").code == "ncm"
    assert match_parser("https://163cn.tv/short").code == "ncm"
    assert match_parser("https://m8.music.126.net/a.mp3").code == "ncm"
    assert match_parser("https://www.xiaoheihe.cn/app/bbs/link/abc123").code == "xiaoheihe"
    assert match_parser("https://www.xiaoheihe.cn/app/topic/game/pc/12345").code == "xiaoheihe"
    assert match_parser("https://www.tiktok.com/@user/video/123").code == "tiktok"
    assert match_parser("https://vt.tiktok.com/abc").code == "tiktok"


def test_acfun_parses_video_info() -> None:
    info = {
        "title": "AcFun 标题",
        "description": "简介",
        "user": {"name": "UP主", "avatar": "https://img.example/avatar.jpg"},
        "createTime": "2024-12-01",
        "coverUrl": "https://img.example/cover.jpg",
    }
    page = f"<script>window.videoInfo ={json.dumps(info)}</script>"
    client = FakeClient(responses={"quickViewId=videoInfo_new": FakeResponse(body=page.encode())})

    result = acfun.parse("https://www.acfun.cn/v/ac12345", _context(), client)

    assert result.platform == "acfun"
    assert result.title == "AcFun 标题"
    assert result.text == "简介"
    assert result.author == "UP主"
    assert result.timestamp is not None
    assert result.media[0].kind == "image"
    assert result.media[0].url == "https://img.example/cover.jpg"


def test_ncm_parses_song_metadata_and_audio() -> None:
    client = FakeClient(
        json_payloads={
            "song/detail": {
                "songs": [
                    {
                        "name": "晴天",
                        "alias": ["Sunny"],
                        "album": {"name": "叶惠美", "picUrl": "https://img.example/album.jpg"},
                        "artists": [{"name": "周杰伦", "img1v1Url": "https://img.example/avatar.jpg"}],
                        "duration": 269000,
                    }
                ]
            },
            "enhance/player/url": {"data": [{"url": "https://audio.example/song.mp3"}]},
        }
    )

    result = ncm.parse("https://music.163.com/#/song?id=186016", _context(), client)

    assert result.platform == "ncm"
    assert result.title == "晴天（Sunny）"
    assert result.text == "专辑：叶惠美"
    assert result.author == "周杰伦"
    assert result.media[0].kind == "audio"
    assert result.media[0].url == "https://audio.example/song.mp3"
    assert result.media[0].file_name == "晴天（Sunny）.mp3"
    assert result.media[0].duration == 269


def test_ncm_direct_mp3_without_network() -> None:
    result = ncm.parse("https://m8.music.126.net/path/song.mp3", _context(), FakeClient())

    assert result.media[0].kind == "audio"
    assert result.media[0].url == "https://m8.music.126.net/path/song.mp3"


def test_xiaoheihe_parses_og_metadata() -> None:
    page = (
        "<html><head>"
        '<meta property="og:title" content="小黑盒标题" />'
        '<meta property="og:description" content="小黑盒简介" />'
        '<meta property="og:image" content="https://img.example/xhh.jpg" />'
        "</head></html>"
    )
    client = FakeClient(responses={"bbs/link/abc123": FakeResponse(body=page.encode())})

    result = xiaoheihe.parse("https://www.xiaoheihe.cn/app/bbs/link/abc123", _context(), client)

    assert result.platform == "xiaoheihe"
    assert result.title == "小黑盒标题"
    assert result.text == "小黑盒简介"
    assert result.media[0].kind == "image"
    assert result.media[0].url == "https://img.example/xhh.jpg"
    assert result.media[0].headers.get("Referer") == "https://www.xiaoheihe.cn/"


def test_xiaoheihe_parses_nuxt_payload() -> None:
    payload = [
        {"title": 1, "description": 2, "user": 3, "text": 4},
        "小黑盒 Nuxt 标题",
        "Nuxt 简介",
        {"username": 5, "avatar": 6},
        "",
        "Nuxt 作者",
        "https://img.example/avatar.jpg",
    ]
    page = (
        '<script id="__NUXT_DATA__" type="application/json">'
        f"{json.dumps(payload)}</script>"
    )
    client = FakeClient(responses={"bbs/link/nuxt123": FakeResponse(body=page.encode())})

    result = xiaoheihe.parse("https://www.xiaoheihe.cn/app/bbs/link/nuxt123", _context(), client)

    assert result.title == "小黑盒 Nuxt 标题"
    assert result.text == "Nuxt 简介"
    assert result.author == "Nuxt 作者"
    assert result.avatar_url == "https://img.example/avatar.jpg"


def test_xiaoheihe_falls_back_to_link_card_on_http_error() -> None:
    client = FakeClient(
        responses={"bbs/link/abc123": FakeResponse(body=b"", status_code=403)}
    )

    result = xiaoheihe.parse("https://www.xiaoheihe.cn/app/bbs/link/abc123", _context(), client)

    assert result.title == "小黑盒动态 abc123"
    assert result.url == "https://www.xiaoheihe.cn/app/bbs/link/abc123"
    assert result.media == ()


def test_tiktok_parses_video_fixture() -> None:
    data = {
        "__DEFAULT_SCOPE__": {
            "webapp.video-detail": {
                "itemInfo": {
                    "itemStruct": {
                        "desc": "TikTok 标题",
                        "createTime": 1700000000,
                        "author": {
                            "nickname": "TikTok 作者",
                            "avatarThumb": "https://img.example/avatar.jpg",
                        },
                        "video": {
                            "playAddr": "https://video.example/tiktok.mp4",
                            "cover": "https://img.example/cover.jpg",
                            "duration": 15,
                        },
                    }
                }
            }
        }
    }
    page = (
        '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        f"{json.dumps(data)}</script>"
    )
    client = FakeClient(responses={"tiktok.com/@user": FakeResponse(body=page.encode())})

    result = tiktok.parse("https://www.tiktok.com/@user/video/123", _context(), client)

    assert result.platform == "tiktok"
    assert result.title == "TikTok 标题"
    assert result.author == "TikTok 作者"
    assert result.timestamp == 1700000000
    assert result.media[0].kind == "video"
    assert result.media[0].url == "https://video.example/tiktok.mp4"
    assert result.media[0].cover_url == "https://img.example/cover.jpg"
    assert result.media[0].headers.get("Referer") == "https://www.tiktok.com/"


def test_tiktok_parses_image_post_fixture() -> None:
    data = {
        "__DEFAULT_SCOPE__": {
            "webapp.video-detail": {
                "itemInfo": {
                    "itemStruct": {
                        "desc": "图文标题",
                        "author": {"nickname": "图文作者"},
                        "imagePost": {
                            "images": [
                                {"imageURL": {"urlList": ["https://img.example/1.jpg"]}},
                                {"imageURL": {"urlList": ["https://img.example/2.jpg"]}},
                            ]
                        },
                    }
                }
            }
        }
    }
    page = (
        '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">'
        f"{json.dumps(data)}</script>"
    )
    client = FakeClient(responses={"tiktok.com/@user": FakeResponse(body=page.encode())})

    result = tiktok.parse("https://www.tiktok.com/@user/photo/123", _context(), client)

    assert [item.kind for item in result.media] == ["image", "image"]
    assert result.media[0].url == "https://img.example/1.jpg"


def test_tiktok_falls_back_to_link_card_without_embedded_data() -> None:
    page = '<html><head><meta property="og:title" content="兜底标题" /></head></html>'
    client = FakeClient(responses={"tiktok.com/@user": FakeResponse(body=page.encode())})

    result = tiktok.parse("https://www.tiktok.com/@user/video/123", _context(), client)

    assert result.title == "兜底标题"
    assert result.url == "https://www.tiktok.com/@user/video/123"
    assert result.media == ()

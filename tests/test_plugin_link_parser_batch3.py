from __future__ import annotations

import json

from app.services.plugin_runtime.http_client import PluginHttpError
from plugins.link_parser.parsers import instagram, twitter, youtube
from plugins.link_parser.service import match_parser


class _FakeResponse:
    def __init__(
        self,
        *,
        body: bytes = b"",
        url: str = "",
        status_code: int = 200,
    ) -> None:
        self.body = body
        self.url = url
        self.status_code = status_code
        self.headers = {"content-type": "text/html; charset=utf-8"}

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)


class _FakeClient:
    def __init__(self, *, json_payloads=None, responses=None) -> None:
        self.json_payloads = json_payloads or {}
        self.responses = responses or {}
        self.requests: list[str] = []
        self.json_requests: list[str] = []

    def get_json(self, url: str, **kwargs):
        self.json_requests.append(url)
        for marker, payload in self.json_payloads.items():
            if marker in url:
                if isinstance(payload, Exception):
                    raise payload
                return payload
        raise PluginHttpError("no fixture")

    def request(self, method: str, url: str, **kwargs):
        self.requests.append(url)
        for marker, response in self.responses.items():
            if marker in url:
                if isinstance(response, Exception):
                    raise response
                return response
        return _FakeResponse(url=url, status_code=404)


def test_twitter_url_matching() -> None:
    assert match_parser("https://x.com/alice/status/1234567890").code == "twitter"
    assert match_parser("https://mobile.twitter.com/i/status/1234567890").code == "twitter"
    assert match_parser("https://x.com/alice") is None


def test_twitter_parses_tweet_media() -> None:
    payload = {
        "code": 200,
        "message": "OK",
        "tweet": {
            "url": "https://x.com/alice/status/1234567890",
            "text": "Hello from X\nsecond line",
            "author": {
                "screen_name": "alice",
                "name": "Alice",
                "avatar_url": "https://img.example/avatar.jpg",
            },
            "created_timestamp": 1700000000,
            "media": {
                "all": [
                    {"type": "photo", "url": "https://img.example/p1.jpg"},
                    {
                        "type": "video",
                        "url": "https://video.example/v1.mp4",
                        "thumbnail_url": "https://img.example/v1.jpg",
                        "duration": 12.5,
                    },
                ]
            },
        },
    }
    client = _FakeClient(json_payloads={"api.fxtwitter.com/status/1234567890": payload})

    result = twitter.parse(
        "https://x.com/alice/status/1234567890",
        {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.title == "Hello from X"
    assert result.author == "alice"
    assert result.timestamp == 1700000000
    assert [media.kind for media in result.media] == ["image", "video"]
    assert result.media[1].url == "https://video.example/v1.mp4"
    assert result.media[1].cover_url == "https://img.example/v1.jpg"
    assert result.media[1].duration == 12.5
    assert client.json_requests[0].endswith("/status/1234567890")


def test_twitter_degrades_to_link_card() -> None:
    client = _FakeClient(
        json_payloads={"api.fxtwitter.com/status/1234567890": PluginHttpError("blocked")}
    )

    result = twitter.parse(
        "https://x.com/alice/status/1234567890",
        {"headers": {}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.platform == "twitter"
    assert result.url == "https://x.com/alice/status/1234567890"
    assert result.media == ()
    assert "alice" in result.title


def _youtube_page(details: dict) -> bytes:
    payload = {"videoDetails": details}
    return (
        "<html><script>var ytInitialPlayerResponse = "
        f"{json.dumps(payload)};</script></html>"
    ).encode("utf-8")


def test_youtube_url_matching() -> None:
    assert match_parser("https://youtu.be/dQw4w9WgXcQ").code == "youtube"
    assert match_parser("https://www.youtube.com/shorts/abc123").code == "youtube"
    assert match_parser("https://www.youtube.com/watch?v=abc123").code == "youtube"
    assert match_parser("https://www.youtube.com/@channel") is None


def test_youtube_parses_public_metadata() -> None:
    page = _youtube_page(
        {
            "title": "视频标题",
            "author": "频道作者",
            "lengthSeconds": "213",
            "shortDescription": "视频简介",
            "thumbnail": {
                "thumbnails": [
                    {"url": "https://img.example/small.jpg", "width": 120},
                    {"url": "https://img.example/large.jpg", "width": 1280},
                ]
            },
        }
    )
    client = _FakeClient(
        responses={"youtube.com/watch": _FakeResponse(body=page, url="https://www.youtube.com/watch?v=abc123")}
    )

    result = youtube.parse(
        "https://youtu.be/abc123",
        {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.title == "视频标题"
    assert result.author == "频道作者"
    assert result.text == "视频简介"
    assert result.media[0].kind == "image"
    assert result.media[0].url == "https://img.example/large.jpg"


def test_youtube_degrades_to_link_card() -> None:
    client = _FakeClient(
        responses={"youtube.com/watch": _FakeResponse(status_code=500, body=b"error")}
    )

    result = youtube.parse(
        "https://www.youtube.com/watch?v=abc123",
        {"headers": {}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.title == "YouTube 视频 abc123"
    assert result.url == "https://www.youtube.com/watch?v=abc123"
    assert result.media == ()


def test_instagram_url_matching() -> None:
    assert match_parser("https://www.instagram.com/p/ABC123/").code == "instagram"
    assert match_parser("https://instagram.com/reel/XYZ789/").code == "instagram"
    assert match_parser("https://www.instagr.am/tv/ABC123/").code == "instagram"


def test_instagram_parses_embed_image_and_caption() -> None:
    page = (
        "<html><script>"
        '{"username":"bob","display_url":"https://img.example/ig1.jpg",'
        '"edge_media_to_caption":{"edges":[{"node":{"text":"标题行\\n正文内容"}}]}}'
        "</script></html>"
    )
    client = _FakeClient(
        responses={"instagram.com/p/ABC123/embed": _FakeResponse(body=page.encode("utf-8"))}
    )

    result = instagram.parse(
        "https://www.instagram.com/p/ABC123/",
        {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.author == "bob"
    assert result.title == "标题行"
    assert result.text == "标题行\n正文内容"
    assert result.media[0].kind == "image"
    assert result.media[0].url == "https://img.example/ig1.jpg"
    assert result.media[0].headers.get("Referer") == "https://www.instagram.com/"


def test_instagram_parses_embed_video() -> None:
    page = (
        "<html><script>"
        '{"username":"bob","display_url":"https://img.example/cover.jpg",'
        '"video_url":"https://video.example/ig.mp4",'
        '"edge_media_to_caption":{"edges":[{"node":{"text":"短视频"}}]}}'
        "</script></html>"
    )
    client = _FakeClient(
        responses={"instagram.com/reel/XYZ789/embed": _FakeResponse(body=page.encode("utf-8"))}
    )

    result = instagram.parse(
        "https://www.instagram.com/reel/XYZ789/",
        {"headers": {}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.media[0].kind == "video"
    assert result.media[0].url == "https://video.example/ig.mp4"
    assert result.media[0].cover_url == "https://img.example/cover.jpg"


def test_instagram_degrades_to_link_card() -> None:
    client = _FakeClient(
        responses={"instagram.com/p/ABC123/embed": _FakeResponse(status_code=404)}
    )

    result = instagram.parse(
        "https://www.instagram.com/p/ABC123/",
        {"headers": {}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.title == "Instagram 帖子 ABC123"
    assert result.url == "https://www.instagram.com/p/ABC123/"
    assert result.media == ()

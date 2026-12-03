from __future__ import annotations

import json

from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.parsers import bilibili, kuaishou, xhs
from plugins.link_parser.service import build_replies, find_url, match_parser


class _FakeResponse:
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


class _FakeClient:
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
        return _FakeResponse(body=b"image-bytes", url=url)


def test_find_url_and_match_parser() -> None:
    assert find_url("看看 https://www.bilibili.com/video/BV1GJ411x7h7。") == "https://www.bilibili.com/video/BV1GJ411x7h7"
    assert match_parser("https://www.bilibili.com/video/BV1GJ411x7h7").code == "bilibili"
    assert match_parser("https://xhslink.com/abc").code == "xhs"
    assert match_parser("https://v.kuaishou.com/abc").code == "kuaishou"
    assert match_parser("https://example.com/abc") is None


def test_xhs_parser_extracts_note_image() -> None:
    xhs_id = "abc123"
    state = {
        "note": {
            "noteDetailMap": {
                xhs_id: {
                    "note": {
                        "type": "normal",
                        "title": "标题",
                        "desc": "正文",
                        "user": {"nickname": "作者", "avatar": "https://img.example/avatar.jpg"},
                        "imageList": [{"urlDefault": "https://img.example/1.jpg"}],
                    }
                }
            }
        }
    }
    html = f"<script>window.__INITIAL_STATE__={json.dumps(state)}</script>"
    client = _FakeClient(responses={"xiaohongshu.com/explore": _FakeResponse(body=html.encode(), url="")})

    result = xhs.parse(
        f"https://www.xiaohongshu.com/explore/{xhs_id}?xsec_token=x",
        {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.title == "标题"
    assert result.author == "作者"
    assert result.media[0].kind == "image"
    assert result.media[0].url == "https://img.example/1.jpg"


def test_kuaishou_parser_extracts_video() -> None:
    payload = {
        "k": {
            "result": 1,
            "photo": {
                "caption": "快手标题",
                "timestamp": 1700000000000,
                "duration": 12000,
                "userName": "快手作者",
                "headUrl": "https://img.example/avatar.jpg",
                "coverUrls": [{"url": "https://img.example/cover.jpg"}],
                "mainMvUrls": [{"url": "https://video.example/k.mp4"}],
                "ext_params": {"atlas": {}},
            },
        }
    }
    html = f"<script>window.INIT_STATE = {json.dumps(payload)}</script>"
    client = _FakeClient(
        responses={
            "v.kuaishou.com": _FakeResponse(url="https://www.kuaishou.com/short-video/abc"),
            "kuaishou.com/short-video": _FakeResponse(body=html.encode(), url="https://www.kuaishou.com/short-video/abc"),
        }
    )

    result = kuaishou.parse(
        "https://v.kuaishou.com/abc",
        {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.title == "快手标题"
    assert result.author == "快手作者"
    assert result.media[0].kind == "video"
    assert result.media[0].url == "https://video.example/k.mp4"
    assert result.media[0].headers.get("Referer") == "https://v.kuaishou.com/"


def test_bilibili_parser_extracts_video_and_cover() -> None:
    client = _FakeClient(
        json_payloads={
            "web-interface/view": {
                "code": 0,
                "data": {
                    "bvid": "BV1GJ411x7h7",
                    "title": "视频标题",
                    "desc": "简介",
                    "pic": "https://img.example/cover.jpg",
                    "pubdate": 1700000000,
                    "duration": 213,
                    "owner": {"name": "UP主", "face": "https://img.example/avatar.jpg"},
                    "pages": [{"cid": 123, "part": "第一P", "duration": 213}],
                },
            },
            "player/playurl": {
                "code": 0,
                "data": {"durl": [{"url": "https://video.example/bili.mp4"}]},
            },
        }
    )

    result = bilibili.parse(
        "https://www.bilibili.com/video/BV1GJ411x7h7",
        {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.title == "第一P"
    assert result.author == "UP主"
    assert result.media[0].kind == "video"
    assert result.media[0].url == "https://video.example/bili.mp4"
    assert result.media[0].headers.get("Referer") == "https://www.bilibili.com/"


def test_build_replies_text_card_image_and_video() -> None:
    result = LinkParseResult(
        platform="test",
        display_name="测试平台",
        title="标题",
        text="正文",
        author="作者",
        url="https://example.com/post",
        media=(
            LinkMedia(kind="image", url="https://img.example/1.jpg"),
            LinkMedia(kind="video", url="https://video.example/1.mp4"),
        ),
    )
    replies = build_replies(
        _FakeClient(),
        result,
        {
            "send_text": True,
            "send_link_card": True,
            "send_video": True,
            "max_images": 3,
            "max_image_size_mb": 8,
            "max_video_size_mb": 30,
            "timeout_seconds": 10,
        },
    )

    assert [reply["type"] for reply in replies] == ["text", "link", "image", "video"]

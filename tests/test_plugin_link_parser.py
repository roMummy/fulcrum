from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from plugins.link_parser import plugin as link_plugin
from plugins.link_parser.models import LinkMedia, LinkParseResult
from plugins.link_parser.parsers import bilibili, kuaishou, wechat_channel, xhs, xiaoheihe
from plugins.link_parser.service import (
    build_replies,
    enabled_platforms,
    find_supported_url,
    find_url,
    match_parser,
)


class _FakeResponse:
    def __init__(
        self,
        *,
        body: bytes = b"",
        url: str = "",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.body = body
        self.url = url
        self.status_code = status_code
        self.headers = headers or {"content-type": "text/html; charset=utf-8"}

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
        self.request_calls: list[tuple[str, dict]] = []

    def get_json(self, url: str, **kwargs):
        self.requests.append(url)
        if "finger/spi" in url:
            return {"code": 0, "data": {"b_3": "buvid3-test", "b_4": "buvid4-test"}}
        for marker, payload in self.json_payloads.items():
            if marker in url:
                return payload
        raise AssertionError(f"unexpected json url: {url}")

    def request(self, method: str, url: str, **kwargs):
        self.requests.append(url)
        self.request_calls.append((url, kwargs))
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

    assert result.title == "视频标题"
    assert result.author == "UP主"
    assert result.media[0].kind == "video"
    assert result.media[0].url == "https://video.example/bili.mp4"
    assert result.media[0].headers.get("Referer") == "https://www.bilibili.com/"
    assert any("qn=32" in url for url in client.requests)


def test_bilibili_quality_override() -> None:
    client = _FakeClient(
        json_payloads={
            "web-interface/view": {
                "code": 0,
                "data": {
                    "bvid": "BV1GJ411x7h7",
                    "title": "视频标题",
                    "pages": [{"cid": 123, "part": "第一P", "duration": 10}],
                },
            },
            "player/playurl": {"code": 0, "data": {"durl": [{"url": "https://video.example/bili.mp4"}]}},
        }
    )

    bilibili.parse(
        "https://www.bilibili.com/video/BV1GJ411x7h7",
        {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10, "bilibili_quality": "64"}},
        client,
    )

    assert any("qn=64" in url for url in client.requests)


def test_build_replies_caps_video_for_gugatool(monkeypatch) -> None:
    from plugins.link_parser import service

    downloads: list[int] = []

    def fake_download(client, media, timeout, max_bytes, default_user_agent=""):
        downloads.append(max_bytes)
        return b"video"

    monkeypatch.setattr(service, "_download", fake_download)
    monkeypatch.setattr(service, "_download_cover", lambda *args, **kwargs: b"cover")

    result = LinkParseResult(
        platform="bilibili",
        display_name="B站",
        title="标题",
        url="https://www.bilibili.com/video/BV1GJ411x7h7",
        media=(LinkMedia(kind="video", url="https://video.example/bili.mp4", headers={"Referer": "https://www.bilibili.com/"}),),
    )
    config = {"send_text": False, "send_link_card": False, "max_video_size_mb": 100, "timeout_seconds": 10}

    build_replies(_FakeClient(), result, config, channel_type="wechat_gugatool")
    assert downloads[-1] == 14 * 1024 * 1024

    build_replies(_FakeClient(), result, config, channel_type="wechat_ipad")
    assert downloads[-1] == 40 * 1024 * 1024


def test_build_replies_downloads_large_video_in_ranges(monkeypatch) -> None:
    from plugins.link_parser import service

    monkeypatch.setattr(service, "PLUGIN_MAX_RESPONSE_BYTES", 4)
    monkeypatch.setattr(service, "VIDEO_RANGE_CHUNK_BYTES", 4)
    body = b"0123456789"

    class _RangeClient(_FakeClient):
        def request(self, method: str, url: str, **kwargs):
            self.request_calls.append((url, kwargs))
            range_header = str(kwargs["headers"].get("Range") or "")
            if not range_header:
                return _FakeResponse(body=b"cover", url=url)
            start, end = (int(part) for part in range_header.removeprefix("bytes=").split("-"))
            return _FakeResponse(body=body[start : end + 1], url=url, status_code=206)

    result = LinkParseResult(
        platform="bilibili",
        display_name="B站",
        title="标题",
        url="https://www.bilibili.com/video/BV1GJ411x7h7",
        media=(
            LinkMedia(
                kind="video",
                url="https://video.example/bili.mp4",
                cover_url="https://img.example/cover.jpg",
                headers={"Referer": "https://www.bilibili.com/"},
            ),
        ),
    )
    replies = build_replies(
        _RangeClient(),
        result,
        {"send_text": False, "send_link_card": False, "max_video_size_mb": 10, "timeout_seconds": 10},
        channel_type="wechat_gugatool",
    )

    assert replies[0]["type"] == "video"
    assert len(replies[0]["base64"]) == 16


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


def test_xiaoheihe_api_parses_video() -> None:
    payload = {
        "status": "ok",
        "result": {
            "link": {
                "title": "Gta6的尽头还会是空气墙吗？",
                "description": "大家有探索过其他地方出发的路线吗",
                "text": "大家有探索过其他地方出发的路线吗",
                "has_video": 1,
                "video_url": "https://video.example/x.mp4",
                "video_thumb": "https://img.example/cover.webp",
                "user": {"username": "JiangYun", "avatar": "https://img.example/a.webp"},
            }
        },
    }
    client = _FakeClient(
        responses={"api.xiaoheihe.cn/bbs/app/link/tree": _FakeResponse(body=json.dumps(payload).encode())}
    )

    result = xiaoheihe.parse(
        "https://api.xiaoheihe.cn/v3/bbs/app/api/web/share?link_id=362972e9596f&h_camp=link",
        {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert result.title == "Gta6的尽头还会是空气墙吗？"
    assert result.author == "JiangYun"
    assert result.media[0].kind == "video"
    assert result.media[0].url == "https://video.example/x.mp4"
    assert result.media[0].cover_url == "https://img.example/cover.webp"
    assert result.media[0].headers.get("Referer") == "https://www.xiaoheihe.cn/"


def test_xiaoheihe_api_parses_body_images() -> None:
    text = json.dumps(
        [
            {"type": "img", "url": "https://img.example/1.jpg"},
            {"type": "text", "text": '<p>正文</p><img src="https://img.example/2.jpg">'},
        ]
    )
    payload = {
        "status": "ok",
        "result": {"link": {"title": "图文标题", "text": text, "user": {"username": "作者"}}},
    }
    client = _FakeClient(
        responses={"api.xiaoheihe.cn/bbs/app/link/tree": _FakeResponse(body=json.dumps(payload).encode())}
    )

    result = xiaoheihe.parse(
        "https://www.xiaoheihe.cn/app/bbs/link/abc123",
        {"headers": {"User-Agent": "test"}, "config": {"timeout_seconds": 10}},
        client,
    )

    assert [media.kind for media in result.media] == ["image", "image"]
    assert [media.url for media in result.media] == [
        "https://img.example/1.jpg",
        "https://img.example/2.jpg",
    ]
    assert result.text == "正文"


def test_xiaoheihe_signature_contains_rnd16() -> None:
    params = xiaoheihe._signed_params("/bbs/app/link/tree")

    assert params["_rnd"].startswith("16:")
    assert len(params["hkey"]) == 7
    assert isinstance(params["_time"], int)
    assert len(params["nonce"]) == 32


def test_download_ranges_rejects_oversized_source() -> None:
    from plugins.link_parser import service

    class _BigClient:
        def request(self, method: str, url: str, **kwargs):
            return _FakeResponse(
                body=b"0123",
                url=url,
                status_code=206,
                headers={"content-range": "bytes 0-3/100"},
            )

    with pytest.raises(service._VideoTooLarge):
        service._download_ranges(_BigClient(), "https://video.example/x.mp4", {}, 10, 10)


def test_load_video_transcodes_oversized_source(monkeypatch) -> None:
    from plugins.link_parser import service

    monkeypatch.setattr(service, "PLUGIN_MAX_RESPONSE_BYTES", 4)
    calls: list[int] = []
    monkeypatch.setattr(
        service,
        "_transcode_video",
        lambda client, media, max_bytes, default_user_agent="": calls.append(max_bytes) or b"transcoded",
    )

    class _RangeProbeClient:
        def request(self, method: str, url: str, **kwargs):
            return _FakeResponse(
                body=b"0",
                url=url,
                status_code=206,
                headers={"content-range": "bytes 0-0/200"},
            )

    media = LinkMedia(
        kind="video",
        url="https://video.example/x.mp4",
        headers={"Referer": "https://www.xiaoheihe.cn/"},
    )

    assert service._load_video(_RangeProbeClient(), media, 10, 100) == b"transcoded"
    assert calls == [100]


def test_build_replies_sends_cover_when_video_too_large(monkeypatch) -> None:
    from plugins.link_parser import service

    monkeypatch.setattr(service, "_load_video", lambda *args, **kwargs: b"")
    monkeypatch.setattr(service, "_download_cover", lambda *args, **kwargs: b"cover")
    result = LinkParseResult(
        platform="xiaoheihe",
        display_name="小黑盒",
        title="标题",
        url="https://www.xiaoheihe.cn/app/bbs/link/abc123",
        media=(
            LinkMedia(
                kind="video",
                url="https://video.example/x.mp4",
                cover_url="https://img.example/cover.webp",
                headers={"Referer": "https://www.xiaoheihe.cn/"},
            ),
        ),
    )

    replies = build_replies(
        _FakeClient(),
        result,
        {"send_text": False, "send_link_card": False, "max_video_size_mb": 100, "timeout_seconds": 10},
        channel_type="wechat_gugatool",
    )

    assert [reply["type"] for reply in replies] == ["image"]


def test_xiaoheihe_api_client_uses_approved_proxy(monkeypatch) -> None:
    from app.services.plugin_runtime import proxy as proxy_module

    endpoint = proxy_module.PluginProxyEndpoint("http", "172.17.0.1", 7890)
    calls: list[str] = []
    monkeypatch.setattr(proxy_module, "approved_proxy", lambda url, bypass="": calls.append(url) or endpoint)

    base = _FakeClient()
    client = xiaoheihe._api_client(base, {"proxy_url": "http://172.17.0.1:7890"})

    assert client is not base
    assert calls == ["http://172.17.0.1:7890"]
    assert xiaoheihe._api_client(base, {}) is base


def test_enabled_platforms_uses_switches_and_legacy_list() -> None:
    assert enabled_platforms({"enable_bilibili": True, "enable_xhs": False}) == ("bilibili",)
    assert enabled_platforms({"enabled_platforms": ["xhs"]}) == ("xhs",)


def test_wechat_channel_context_matching() -> None:
    finder = SimpleNamespace(
        chat_type="group",
        message_type="video_channel",
        content="[视频号] 标题",
        channel_type="wechat_gugatool",
        normalized_event={"details": {"appmsg": {"video_channel": {"object_id": "1", "object_nonce_id": "nonce"}}}},
        binding_config={},
    )
    assert link_plugin.matches_event(finder)["matched"] is True

    sph = SimpleNamespace(
        chat_type="group",
        message_type="text",
        content="https://weixin.qq.com/sph/AxsbbfRtJa",
        channel_type="wechat_ipad",
        normalized_event={},
        binding_config={},
    )
    assert link_plugin.matches_event(sph)["matched"] is True
    assert find_supported_url("https://weixin.qq.com/sph/AxsbbfRtJa") == ""


def test_wechat_channel_extracts_finder_ids() -> None:
    details = {"appmsg": {"video_channel": {"object_id": "123", "object_nonce_id": "nonce-1"}}}
    assert wechat_channel.extract_finder_ids(details) == ("123", "nonce-1")
    xml = (
        '<msg><finderFeed><objectId><![CDATA[15057483877242116331]]></objectId>'
        "<objectNonceId>nonce-2</objectNonceId></finderFeed></msg>"
    )
    assert wechat_channel.extract_finder_ids({"content_xml": xml}) == ("15057483877242116331", "nonce-2")


def test_wechat_channel_parses_sph_link() -> None:
    client = _FakeClient(
        json_payloads={
            "dudunas": {
                "video_url": "https://video.example/w.mp4",
                "cover_url": "https://img.example/w.jpg",
                "title": "视频号标题",
                "author": "视频号作者",
            }
        }
    )
    result = wechat_channel.parse_context(
        {"content": "https://weixin.qq.com/sph/AxsbbfRtJa", "normalized_event": {}, "execution": None},
        {
            "wechat_channel_parse_api_url": "https://api.dudunas.top/api/sphshortlink",
            "wechat_channel_parse_api_secret": "test-secret",
            "timeout_seconds": 10,
        },
        client,
    )

    assert result.platform == "wechat_channel"
    assert result.title == "视频号标题"
    assert result.author == "视频号作者"
    assert result.url == "https://weixin.qq.com/sph/AxsbbfRtJa"
    assert result.media[0].kind == "video"
    assert result.media[0].headers.get("Referer") == "https://channels.weixin.qq.com/"


def test_wechat_channel_finder_feed_uses_guga_share_url(monkeypatch) -> None:
    client = _FakeClient(
        json_payloads={
            "dudunas": {
                "video_url": "https://video.example/w.mp4",
                "cover_url": "https://img.example/w.jpg",
                "title": "视频号标题",
            }
        }
    )
    captured: dict[str, object] = {}

    def fake_share_url(**kwargs):
        captured.update(kwargs)
        return "https://weixin.qq.com/sph/AxsbbfRtJa"

    monkeypatch.setattr(wechat_channel, "get_share_url_via_gugatool", fake_share_url)
    result = wechat_channel.parse_context(
        {
            "content": "[视频号] 标题",
            "normalized_event": {"details": {"appmsg": {"video_channel": {"object_id": "123", "object_nonce_id": "nonce"}}}},
            "execution": SimpleNamespace(tenant_id=1, channel_id=4, channel_type="wechat_gugatool"),
        },
        {"timeout_seconds": 10},
        client,
    )

    assert result.media[0].kind == "video"
    assert captured["object_id"] == "123"
    assert captured["object_nonce_id"] == "nonce"

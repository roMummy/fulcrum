from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.plugin_runtime.contracts import PluginExecutionContext, PluginExecutionRequest
from app.services.plugin_runtime.http_client import PluginHttpError
from plugins.wechat_channel_parser import plugin, service


class _FakeResponse:
    def __init__(self, content_length: str = "1024") -> None:
        self.headers = {"content-length": content_length}


class _FakeClient:
    def __init__(self, payload: dict | None = None, *, fail_head: bool = False) -> None:
        self.payload = payload or {}
        self.fail_head = fail_head
        self.requested_urls: list[str] = []

    def get_json(self, url: str, **kwargs):
        self.requested_urls.append(url)
        return self.payload

    def request(self, method: str, url: str, **kwargs):
        self.requested_urls.append(url)
        if self.fail_head:
            raise PluginHttpError("head failed")
        return _FakeResponse()


def test_extract_sph_url_strips_punctuation_and_rejects_other_hosts() -> None:
    assert service.extract_sph_url("看这个 https://weixin.qq.com/sph/AxsbbfRtJa。") == "https://weixin.qq.com/sph/AxsbbfRtJa"
    assert service.extract_sph_url("https://evil.example/sph/abc") == ""
    assert service.extract_sph_url("没有短链") == ""


def test_extract_finder_ids_prefers_structured_details() -> None:
    details = {"appmsg": {"video_channel": {"object_id": "15057483877242116331", "object_nonce_id": "nonce-1"}}}
    assert service.extract_finder_ids(details) == ("15057483877242116331", "nonce-1")


def test_extract_finder_ids_falls_back_to_xml_and_json() -> None:
    xml = (
        '<msg><finderFeed><objectId><![CDATA[15057483877242116331]]></objectId>'
        "<objectNonceId>nonce-2</objectNonceId></finderFeed></msg>"
    )
    assert service.extract_finder_ids({"content_xml": xml}) == ("15057483877242116331", "nonce-2")
    assert service.extract_finder_ids(None, '{"objectId":"123","objectNonceId":"nonce-3"}') == ("123", "nonce-3")


def test_extract_share_url_walks_nested_command_result() -> None:
    payload = {"Code": 0, "Data": {"shareURL": "https://weixin.qq.com/sph/AxsbbfRtJa"}}
    assert service.extract_share_url(payload) == "https://weixin.qq.com/sph/AxsbbfRtJa"


def test_normalize_old_dudunas_result() -> None:
    media = service.normalize_parse_result(
        {
            "video_url": "https://video.example/a.mp4",
            "cover_url": "https://video.example/a.jpg",
            "title": "标题",
            "author": "作者",
        },
        "https://weixin.qq.com/sph/abc",
    )
    assert media == {
        "video_url": "https://video.example/a.mp4",
        "cover_url": "https://video.example/a.jpg",
        "title": "标题",
        "author": "作者",
        "share_url": "https://weixin.qq.com/sph/abc",
    }


def test_normalize_parse_sph_result() -> None:
    media = service.normalize_parse_result(
        {
            "data": {
                "feedInfo": {
                    "videoUrl": "https://video.example/b.mp4",
                    "coverUrl": "https://video.example/b.jpg",
                    "description": "另一个标题",
                    "nickname": "另一个作者",
                }
            }
        },
        "https://weixin.qq.com/sph/def",
    )
    assert media["video_url"] == "https://video.example/b.mp4"
    assert media["cover_url"] == "https://video.example/b.jpg"
    assert media["title"] == "另一个标题"
    assert media["author"] == "另一个作者"


def test_matches_event_handles_sph_and_finder_feed() -> None:
    sph = SimpleNamespace(
        chat_type="group",
        message_type="text",
        content="https://weixin.qq.com/sph/AxsbbfRtJa",
        channel_type="wechat_ipad",
        normalized_event={},
    )
    assert plugin.matches_event(sph)["matched"] is True

    feed = SimpleNamespace(
        chat_type="group",
        message_type="video_channel",
        content="[视频号] 标题",
        channel_type="wechat_gugatool",
        normalized_event={"details": {"appmsg": {"video_channel": {"object_id": "1", "object_nonce_id": "n"}}}},
    )
    assert plugin.matches_event(feed)["matched"] is True

    non_guga = SimpleNamespace(
        chat_type="group",
        message_type="video_channel",
        content="[视频号] 标题",
        channel_type="wechat_ipad",
        normalized_event={"details": {"appmsg": {"video_channel": {"object_id": "1", "object_nonce_id": "n"}}}},
    )
    assert plugin.matches_event(non_guga)["matched"] is False


def test_execute_sph_link_builds_card_and_video(monkeypatch) -> None:
    fake = _FakeClient(
        {
            "video_url": "https://video.example/a.mp4",
            "cover_url": "https://video.example/a.jpg",
            "title": "标题",
            "author": "作者",
        }
    )
    monkeypatch.setattr(plugin, "PluginHttpClient", lambda: fake)
    request = PluginExecutionRequest(
        action="execute",
        config={
            "parse_api_url": "https://api.dudunas.top/api/sphshortlink",
            "parse_api_secret": "test-secret",
            "send_video": True,
            "max_video_size_mb": 80,
            "timeout_seconds": 25,
        },
        payload={"content": "https://weixin.qq.com/sph/AxsbbfRtJa"},
        context=None,
    )

    result = plugin.execute_action(request)

    assert result.ok is True
    replies = result.output["replies"]
    assert [reply["type"] for reply in replies] == ["link", "video"]
    assert "AppSecret=test-secret" in fake.requested_urls[0]


def test_execute_finder_feed_uses_guga_command(monkeypatch) -> None:
    fake = _FakeClient(
        {
            "data": {
                "feedInfo": {
                    "videoUrl": "https://video.example/b.mp4",
                    "coverUrl": "https://video.example/b.jpg",
                    "description": "标题",
                    "nickname": "作者",
                }
            }
        }
    )
    monkeypatch.setattr(plugin, "PluginHttpClient", lambda: fake)
    captured: dict[str, object] = {}

    def fake_share_url(**kwargs):
        captured.update(kwargs)
        return "https://weixin.qq.com/sph/AxsbbfRtJa"

    monkeypatch.setattr(plugin, "get_share_url_via_gugatool", fake_share_url)
    request = PluginExecutionRequest(
        action="execute",
        config={"parse_api_url": "https://api.dudunas.top/api/sphshortlink", "send_video": False},
        payload={
            "content": "[视频号] 标题",
            "normalized_event": {"details": {"appmsg": {"video_channel": {"object_id": "123", "object_nonce_id": "nonce"}}}},
        },
        context=PluginExecutionContext(
            tenant_id=1,
            binding_id=1,
            bot_id=1,
            channel_id=4,
            channel_type="wechat_gugatool",
            chat_type="group",
            message_type="video_channel",
        ),
    )

    result = plugin.execute_action(request)

    assert result.ok is True
    assert captured["object_id"] == "123"
    assert captured["object_nonce_id"] == "nonce"
    assert [reply["type"] for reply in result.output["replies"]] == ["link"]


def test_execute_without_identifiers_returns_clear_error() -> None:
    request = PluginExecutionRequest(
        action="execute",
        config={},
        payload={"content": "没有视频号内容"},
        context=None,
    )

    result = plugin.execute_action(request)

    assert result.ok is False
    assert result.output["provider_status"] == "share_url_required"


def test_build_replies_skips_video_when_head_fails() -> None:
    fake = _FakeClient(fail_head=True)
    replies = service.build_replies(
        fake,
        {"video_url": "https://video.example/a.mp4", "cover_url": "https://video.example/a.jpg", "title": "标题", "author": "作者"},
        send_video=True,
        max_video_size_mb=80,
        timeout_seconds=10,
    )
    assert [reply["type"] for reply in replies] == ["link"]


def test_build_replies_skips_video_over_limit() -> None:
    fake = _FakeClient()
    fake.request = lambda method, url, **kwargs: _FakeResponse(str(2 * 1024 * 1024))  # type: ignore[method-assign]
    replies = service.build_replies(
        fake,
        {"video_url": "https://video.example/a.mp4", "cover_url": "", "title": "", "author": ""},
        send_video=True,
        max_video_size_mb=1,
        timeout_seconds=10,
    )
    assert [reply["type"] for reply in replies] == ["link"]

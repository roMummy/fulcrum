"""Codex reset forecast plugin unit tests (fictional forecast payloads)."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.plugin_runtime.contracts import PluginExecutionContext, PluginExecutionRequest
from plugins.codex_reset import plugin, service


def _sample_timeline(*, event_id: str = "evt-announce", confirmed: bool = False,
                     observation: str = "unknown", announced_at: str = "2026-12-01T06:13:00.000Z") -> dict:
    return {
        "stats": {"reset": 65, "credits": 21},
        "events": [
            {
                "id": event_id,
                "date": "2026-12-02",
                "type": "reset",
                "summary": "Global reset tomorrow around 4pm PST. We're so back https://t.co/abc",
                "url": f"https://x.com/thsottiaux/status/{event_id}",
                "announced_at": announced_at,
                "effective_at": None,
                "official_window": {
                    "label": "deadline",
                    "start_at": "2026-12-02T00:00:00.000Z",
                    "end_at": "2026-12-02T01:00:00.000Z",
                },
                "reset_kind": None,
                "announcement_state": "announced" if not confirmed else "none",
                "observation_result": observation,
                "confirmed": confirmed,
            }
        ],
    }


def _sample_payload(*, prob_24h: int = 17, prob_48h: int = 32, alert_id: str = "evt-announce",
                    last_reset_at: str = "2026-12-01T06:13:00.000Z",
                    alert_kind: str = "reset", alert_state: str = "pending") -> dict:
    return {
        "mode": "model",
        "updated_at": "2026-12-21T08:05:50.068Z",
        "confidence": "medium",
        "last_reset_at": last_reset_at,
        "age_days": 0.0,
        "time_window": {"label": "3 AM - 6 AM", "timezone": "UTC"},
        "latest_alert": {
            "id": alert_id, "kind": alert_kind, "state": alert_state,
            "summary": "Reset observed by operator; confirmed by Tibo.",
            "url": f"https://x.com/thsottiaux/status/{alert_id}",
            "source_at": last_reset_at,
        },
        "probabilities": {"rounded_24h": 11, "rounded_48h": 20},
        "reset_outlook": {
            "probabilities": {
                "rounded_24h": prob_24h, "rounded_48h": prob_48h,
                "range_24h": {"lower": 0.072, "upper": 0.36},
                "range_48h": {"lower": 0.169, "upper": 0.511},
            },
            "pace": {"days": 6.0, "copy": {"zh": {"value": "~6.0d", "chip": "近期节奏 ≈ 每 6.0 天"}}},
        },
    }


def _snapshot(**payload_kwargs):
    timeline_kwargs = {}
    for key in ("event_id", "confirmed", "observation", "announced_at"):
        if key in payload_kwargs:
            timeline_kwargs[key] = payload_kwargs.pop(key)
    payload = _sample_payload(**payload_kwargs)
    return service.snapshot_from_payload(payload, _sample_timeline(**timeline_kwargs))


def _config(**overrides):
    raw = {
        "daily_summary_enabled": False,
        "probability_alert_percent": 50,
        "probability_cooldown_hours": 6,
    }
    raw.update(overrides)
    return service.load_config(raw)


def test_snapshot_supports_outlook_and_timeline_stats():
    snap = _snapshot()
    assert (snap.prob_24h, snap.prob_48h) == (17, 32)
    assert snap.range_24h == (7, 36)
    assert snap.range_48h == (17, 51)
    assert snap.reset_count == 65
    assert snap.avg_interval_days == 6.0
    assert snap.timeline_events and snap.timeline_events[0]["id"] == "evt-announce"


def test_command_reply_contains_speed_report_sections(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(service, "fetch_snapshot", lambda _cfg: _snapshot())
    result = plugin.execute_message_action(None, PluginExecutionRequest(
        action="execute", config={}, payload={"content": "重置预测"}, context=None,
    ))
    text = result.output["reply_text"]
    assert "Codex重置速报" in text
    assert "24 小时重置概率：17%（区间 7%–36%）" in text
    assert "48 小时重置概率：32%（区间 17%–51%）" in text
    assert "📅 重置预告" in text
    assert "🕐 公告时间 2026-12-01 14:13" in text
    assert "⏳ 计划时间 2026-12-02 08:00 ~ 2026-12-02 09:00" in text
    assert "🔄 类型：常规额度重置" in text
    assert "📝 原文 Global reset tomorrow around 4pm PST. We're so back" in text
    assert "ℹ️ 官方已公告，尚未执行" in text
    assert "📊 累计 65 次 · 距上次 0.0 天 · 平均间隔 6.0 天" in text


def test_event_transition_sends_speed_report_with_translation():
    cfg = _config()
    snap = _snapshot()
    state = {
        "initialized": True,
        "last_alert_id": "old",
        "last_alert_state": "confirmed",
        "last_reset_at": "2026-11-30T00:00:00.000Z",
        "last_event_id": "old",
        "prob_above": False,
        "last_prob_alert_at": 0,
        "last_daily_date": "",
    }
    events, next_state = service.compute_events(
        snap, state, cfg, now=datetime(2026, 12, 1, 14, 20, 0),
        translator=lambda _text: "明天太平洋标准时间下午4点左右全球重置。我们回来了",
    )
    assert len(events) == 1
    report = events[0]
    assert report.startswith("Codex重置速报\n────────────\n📅 重置预告")
    assert "🕐 公告时间 2026-12-01 14:13" in report
    assert "💬 译文 明天太平洋标准时间下午4点左右全球重置。我们回来了" in report
    assert "ℹ️ 官方已公告，尚未执行" in report
    assert "📊 累计 65 次 · 距上次 0.0 天 · 平均间隔 6.0 天" in report
    assert next_state["last_event_id"] == "evt-announce"


def test_initial_push_then_deduplicates():
    cfg = _config()
    snap = _snapshot()
    morning = datetime(2026, 12, 1, 14, 0, 0)
    events, state = service.compute_events(snap, {}, cfg, now=morning)
    assert len(events) == 1
    assert "已开启 Codex 重置推送" in events[0]
    assert state["initialized"] is True
    assert state["last_event_id"] == "evt-announce"
    again, same_state = service.compute_events(snap, state, cfg, now=morning.replace(minute=30))
    assert again == []
    assert same_state == state


def test_confirmed_reset_uses_confirmed_section():
    cfg = _config()
    snap = _snapshot(confirmed=True, observation="reset_observed", alert_state="confirmed")
    state = {
        "initialized": True, "last_alert_id": "old", "last_alert_state": "pending",
        "last_reset_at": "old", "last_event_id": "old", "prob_above": False,
        "last_prob_alert_at": 0, "last_daily_date": "",
    }
    events, _ = service.compute_events(snap, state, cfg, now=datetime(2026, 12, 2, 8, 30, 0))
    assert len(events) == 1
    assert "✅ 重置已确认" in events[0]
    assert "ℹ️ 官方已确认，已执行" in events[0]


def test_probability_alert_only_on_crossing_threshold():
    cfg = _config(probability_alert_percent=50)
    base = _snapshot(prob_24h=20, alert_state="confirmed", last_reset_at="2026-12-19T21:56:02.000Z")
    _, state = service.compute_events(base, {}, cfg, now=datetime(2026, 12, 21, 8, 0, 0))
    assert state["prob_above"] is False

    high = _snapshot(prob_24h=62, prob_48h=80, alert_state="confirmed", last_reset_at="2026-12-19T21:56:02.000Z")
    events, next_state = service.compute_events(high, state, cfg, now=datetime(2026, 12, 21, 8, 5, 0))
    assert len(events) == 1
    assert "⚡ 概率预警" in events[0] and "62%" in events[0]
    assert next_state["prob_above"] is True
    repeat, _ = service.compute_events(high, next_state, cfg, now=datetime(2026, 12, 21, 8, 10, 0))
    assert repeat == []


def test_daily_summary_sent_once_per_day():
    cfg = _config(daily_summary_enabled=True, daily_summary_time="09:00")
    snap = _snapshot(alert_state="confirmed", last_reset_at="2026-12-19T21:56:02.000Z")
    events, state = service.compute_events(snap, {}, cfg, now=datetime(2026, 12, 21, 8, 59, 0))
    assert len(events) == 1  # initial summary only; 09:00 not reached yet
    assert state["last_daily_date"] == ""

    events, state = service.compute_events(snap, state, cfg, now=datetime(2026, 12, 21, 9, 0, 0))
    assert len(events) == 1 and "📅 每日预测" in events[0]
    assert state["last_daily_date"] == "2026-12-21"

    later, state2 = service.compute_events(snap, state, cfg, now=datetime(2026, 12, 21, 10, 0, 0))
    assert later == []
    assert state2["last_daily_date"] == "2026-12-21"


def test_interval_schedule_defaults_to_30_minutes():
    from app.services.plugin_manifest import parse_manifest, read_schedules

    path = Path(__file__).resolve().parents[1] / "plugins/codex_reset/config.toml"
    schedules, errors = read_schedules(parse_manifest(path.read_text(encoding="utf-8")))
    assert errors == []
    assert len(schedules) == 1
    item = schedules[0]
    assert (item.action, item.kind, item.interval_key, item.enabled_key) == (
        "codex_reset_poll", "interval", "poll_interval_seconds", "auto_push_enabled",
    )
    assert (item.default_interval, item.min_interval, item.max_interval) == (1800, 300, 7200)
    assert service.load_config({}).poll_interval_seconds == 1800
    assert service.load_config({}).daily_summary_enabled is False


def test_scheduled_action_queues_initial_summary_and_saves_state(monkeypatch: pytest.MonkeyPatch):
    binding = SimpleNamespace(id=7, tenant_id=1, bot_id=3)
    conversation = SimpleNamespace(
        id=11, channel_id=4, external_id="room@chatroom", chat_type="group",
    )

    class FakeDB:
        def get(self, _model, _id):
            return binding

    queued = {}
    saved = {}

    monkeypatch.setattr(service, "fetch_snapshot", lambda _cfg: _snapshot())
    monkeypatch.setattr(service, "now_shanghai", lambda: datetime(2026, 12, 1, 14, 0, 0))
    monkeypatch.setattr(service, "_resolve_target_conversations", lambda *a, **k: [conversation])
    monkeypatch.setattr(service, "_schedule_override_chatrooms", lambda *a, **k: set())
    monkeypatch.setattr(service, "_load_states", lambda *a, **k: ({}, {}))

    def fake_save(_db, _binding, updates, *_args):
        saved.update(updates)

    monkeypatch.setattr(service, "_save_states", fake_save)

    def fake_enqueue(_db, **kwargs):
        queued.update(kwargs)
        queued["payloads"] = kwargs["payload_builder"](conversation, None)
        return {
            "job_ids": [101], "failed_targets": [],
            "pushed_conversation_ids": [11], "skipped_conversation_ids": [],
        }

    monkeypatch.setattr(service, "enqueue_outbound_jobs_by_conversation", fake_enqueue)
    context = PluginExecutionContext(tenant_id=1, binding_id=7, bot_id=3)
    request = PluginExecutionRequest(
        action=service.SCHEDULE_ACTION_KEY, config={"gemini_auto_push_enabled": False},
        payload={}, context=context,
    )
    result = service.execute_scheduled_action(FakeDB(), request)
    assert result.ok and result.status == "completed"
    assert result.output["queued_conversation_count"] == 1
    assert queued["plugin_code"] == "codex_reset"
    assert "已开启 Codex 重置推送" in queued["payloads"][0]["content"]
    assert "24 小时重置概率：17%" in queued["payloads"][0]["content"]
    assert saved[11]["initialized"] is True
    assert saved[11]["last_event_id"] == "evt-announce"


def test_manifest_supports_direct_chat_and_subscription_commands():
    from app.services.plugin_manifest import parse_manifest

    path = Path(__file__).resolve().parents[1] / "plugins/codex_reset/config.toml"
    manifest = parse_manifest(path.read_text(encoding="utf-8"))
    assert manifest["capability"]["chat_types"] == ["group", "direct"]
    assert "订阅重置" in manifest["matcher"]["commands"]
    assert "取消订阅重置" in manifest["matcher"]["commands"]


def test_direct_subscribe_command_stores_subscription(monkeypatch: pytest.MonkeyPatch):
    binding = SimpleNamespace(id=7, tenant_id=1, bot_id=3)
    conversation = SimpleNamespace(
        id=11, tenant_id=1, bot_id=3, channel_id=4,
        external_id="wxid_user", chat_type="direct",
    )
    added = []

    class FakeDB:
        def get(self, model, _id):
            return conversation if model.__name__ == "Conversation" else binding

        def scalar(self, _stmt):
            return None

        def add(self, row):
            added.append(row)

        def flush(self):
            return None

    monkeypatch.setattr(service, "format_command_reply", lambda *a, **k: "预测示例")
    context = PluginExecutionContext(tenant_id=1, binding_id=7, bot_id=3, conversation_id=11)
    request = PluginExecutionRequest(
        action="execute", config={}, payload={"command_name": "订阅重置"}, context=context,
    )
    result = plugin.execute_message_action(FakeDB(), request)
    assert result.output["provider_status"] == "subscribed"
    assert "已开启个人 Codex 重置速报订阅" in result.output["reply_text"]
    assert "预测示例" in result.output["reply_text"]
    assert len(added) == 1
    assert added[0].namespace == service.SUBSCRIPTION_NAMESPACE
    assert added[0].state_key == "direct:11"
    assert '"subscribed": true' in added[0].payload_json


def test_group_chat_rejects_personal_subscription():
    binding = SimpleNamespace(id=7, tenant_id=1, bot_id=3)
    conversation = SimpleNamespace(
        id=11, tenant_id=1, bot_id=3, channel_id=4,
        external_id="room@chatroom", chat_type="group",
    )

    class FakeDB:
        def get(self, model, _id):
            return conversation if model.__name__ == "Conversation" else binding

    context = PluginExecutionContext(tenant_id=1, binding_id=7, bot_id=3, conversation_id=11)
    request = PluginExecutionRequest(
        action="execute", config={}, payload={"command_name": "订阅重置"}, context=context,
    )
    result = plugin.execute_message_action(FakeDB(), request)
    assert "私聊" in result.output["reply_text"]


def _gemini_status(*, claim: float = 0.5248, active_watch=None, scheduled_reset=None) -> dict:
    return {
        "meta": {"generated_at": "2026-12-30T02:07:24.831Z"},
        "data": {
            "latest_reset": {
                "id": "2137657618319728735",
                "kind": "reset",
                "reset_type": "full",
                "scope": "all",
                "announced_at": "2026-12-28T21:11:06.000Z",
                "text": "Resetting Gemini quota again for all Antigravity users without changing weekly refresh time!",
                "localized_text": "再次为所有 Antigravity 用户重置 Gemini 配额，且不改变每周刷新时间！",
                "translation_status": "translated",
                "verification": "provisional",
                "source": {
                    "type": "x_post",
                    "author": "_mohansolo",
                    "url": "https://x.com/_mohansolo/status/2137657618319728735",
                },
            },
            "active_watch": active_watch,
            "scheduled_reset": scheduled_reset,
            "forecast": {
                "claim": claim, "mode": "week", "days": 7, "bound_days": 7,
                "by": "2027-01-06T02:07:24.831Z",
            },
            "checked_at": "2026-12-30T02:06:54.862Z",
            "stats": {
                "total": 21,
                "last_reset_at": "2026-12-28T21:11:06.000Z",
                "days_since_last": 1,
                "avg_interval_days": 11.1,
                "longest_wait_days": 44,
            },
        },
    }


def _gemini_resets() -> dict:
    return {
        "data": [
            {
                "id": "2137657618319728735", "kind": "reset", "reset_type": "full",
                "scope": "all", "announced_at": "2026-12-28T21:11:06.000Z",
                "text": "Resetting Gemini quota again for all Antigravity users without changing weekly refresh time!",
                "verification": "provisional",
                "source": {"url": "https://x.com/_mohansolo/status/2137657618319728735"},
            },
            {
                "id": "2136233307503525904", "kind": "reset", "reset_type": "full",
                "scope": "all", "announced_at": "2026-12-24T22:51:24.000Z",
                "text": "Santa is in town with gifts, resetting Gemini quota on Antigravity.",
                "verification": "provisional",
                "source": {"url": "https://x.com/_mohansolo/status/2136233307503525904"},
            },
            {
                "id": "policy-1", "kind": "policy", "reset_type": None,
                "scope": "paid plans", "announced_at": "2026-11-20T18:38:40.000Z",
                "text": "We are rolling out a change to increase cache hit rate on Neon.",
                "verification": "curated",
                "source": {"url": "https://x.com/_mohansolo/status/policy-1"},
            },
        ]
    }


def _gemini_snapshot(**kwargs):
    return service.snapshot_from_gemini_payload(_gemini_status(**kwargs), _gemini_resets())


def test_gemini_snapshot_and_report_format():
    snap = _gemini_snapshot(
        active_watch={"level": "strong", "reset_type": "full", "expires_at": "2026-12-31T00:00:00Z"},
        scheduled_reset={"scheduled_for": "2027-01-01T00:00:00Z", "reset_type": "full", "status": "pending"},
    )
    assert snap.provider == service.PROVIDER_GEMINI
    assert snap.prob_week == 52
    assert snap.reset_count == 21
    assert snap.age_days == 1.0
    assert snap.avg_interval_days == 11.1
    assert snap.timeline_events[0]["id"] == "2137657618319728735"
    assert snap.active_watch and snap.scheduled_reset
    text = service.format_gemini_report(snap, _config())
    assert "Gemini重置速报" in text
    assert "🔮 未来 7 天重置概率：52%" in text
    assert "⏳ 预测截止 2027-01-06 10:07" in text
    assert "📝 最近重置 12-29 05:11，1.0 天前" in text
    assert "👀 活跃观察：强信号 · 全量重置" in text
    assert "📅 已公告计划：2027-01-01 08:00 · 全量重置（待确认）" in text
    assert "📊 累计 21 次 · 距上次 1.0 天 · 平均间隔 11.1 天" in text
    assert "https://gemini-resets.com/" in text
    assert "数据来自 Gemini Resets（CC BY 4.0）" in text


def test_gemini_command_reply_uses_gemini_fetcher(monkeypatch: pytest.MonkeyPatch):
    def _fail(_cfg):
        raise AssertionError("codex fetcher should not be used for gemini command")

    monkeypatch.setattr(service, "fetch_snapshot", _fail)
    monkeypatch.setattr(service, "fetch_gemini_snapshot", lambda _cfg: _gemini_snapshot())
    result = plugin.execute_message_action(None, PluginExecutionRequest(
        action="execute", config={}, payload={"command_name": "gemini重置", "content": "gemini重置"}, context=None,
    ))
    text = result.output["reply_text"]
    assert "Gemini重置速报" in text
    assert "🔮 未来 7 天重置概率：52%" in text
    assert "✅ 全量重置" in text
    assert "💬 译文 再次为所有 Antigravity 用户重置 Gemini 配额，且不改变每周刷新时间！" in text
    assert "数据来自 Gemini Resets（CC BY 4.0）" in text


def test_gemini_event_push_and_dedupe():
    cfg = _config()
    snap = _gemini_snapshot()
    state = {
        "initialized": True,
        "last_alert_id": "", "last_alert_state": "",
        "last_reset_at": "2026-12-24T22:51:24.000Z",
        "last_event_id": "2136233307503525904",
        "prob_above": True,
        "last_prob_alert_at": 0,
        "last_daily_date": "",
    }
    events, next_state = service.compute_events(snap, state, cfg, now=datetime(2026, 12, 30, 10, 0, 0))
    assert len(events) == 1
    assert events[0].startswith("Gemini重置速报\n────────────\n✅ 全量重置")
    assert "💬 译文 再次为所有 Antigravity 用户重置 Gemini 配额，且不改变每周刷新时间！" in events[0]
    assert "ℹ️ 官方已公告，生效以账号用量页为准" in events[0]
    assert next_state["last_event_id"] == "2137657618319728735"
    again, _ = service.compute_events(snap, next_state, cfg, now=datetime(2026, 12, 30, 10, 5, 0))
    assert again == []


def test_gemini_probability_alert_only_on_threshold_crossing():
    cfg = _config(probability_alert_percent=50)
    low = _gemini_snapshot(claim=0.30)
    events, state = service.compute_events(low, {}, cfg, now=datetime(2026, 12, 30, 10, 0, 0))
    assert len(events) == 1 and "已开启 Gemini 重置推送" in events[0]
    assert state["prob_above"] is False

    high = _gemini_snapshot(claim=0.62)
    events, next_state = service.compute_events(high, state, cfg, now=datetime(2026, 12, 30, 10, 5, 0))
    assert len(events) == 1
    assert "⚡ 概率预警" in events[0]
    assert "未来 7 天重置概率升到 62%（阈值 50%）" in events[0]
    assert next_state["prob_above"] is True


def test_resolve_provider_and_gemini_subscription_commands():
    assert service.resolve_provider({"command_name": "gemini重置"}) == service.PROVIDER_GEMINI
    assert service.resolve_provider({"command_name": "重置预测", "command_args": "gemini"}) == service.PROVIDER_GEMINI
    assert service.resolve_provider({"content": "订阅重置 gemini"}) == service.PROVIDER_GEMINI
    assert service.resolve_provider({"command_name": "重置预测"}) == service.PROVIDER_CODEX
    assert service.resolve_operation({"command_name": "gemini订阅重置"}) == "subscribe"
    assert service.resolve_operation({"command_name": "gemini取消订阅重置"}) == "unsubscribe"
    assert service.resolve_operation({"command_name": "订阅重置", "command_args": "gemini"}) == "subscribe"


def test_manifest_commands_include_gemini():
    from app.services.plugin_manifest import parse_manifest

    path = Path(__file__).resolve().parents[1] / "plugins/codex_reset/config.toml"
    manifest = parse_manifest(path.read_text(encoding="utf-8"))
    assert "gemini重置" in manifest["matcher"]["commands"]
    assert "gemini预测" in manifest["matcher"]["commands"]
    assert manifest["runtime"]["gemini_base_url"] == "https://gemini-resets.com"
    assert manifest["runtime"]["gemini_auto_push_enabled"] is True


def test_direct_gemini_subscribe_stores_provider_subscription(monkeypatch: pytest.MonkeyPatch):
    binding = SimpleNamespace(id=7, tenant_id=1, bot_id=3)
    conversation = SimpleNamespace(
        id=11, tenant_id=1, bot_id=3, channel_id=4,
        external_id="wxid_user", chat_type="direct",
    )
    added = []

    class FakeDB:
        def get(self, model, _id):
            return conversation if model.__name__ == "Conversation" else binding

        def scalar(self, _stmt):
            return None

        def add(self, row):
            added.append(row)

        def flush(self):
            return None

    monkeypatch.setattr(service, "format_command_reply", lambda *a, **k: "Gemini 预测示例")
    context = PluginExecutionContext(tenant_id=1, binding_id=7, bot_id=3, conversation_id=11)
    request = PluginExecutionRequest(
        action="execute", config={},
        payload={"command_name": "订阅重置", "command_args": "gemini", "content": "订阅重置 gemini"},
        context=context,
    )
    result = plugin.execute_message_action(FakeDB(), request)
    assert result.output["provider_status"] == "subscribed"
    assert "已开启个人 Gemini 重置速报订阅" in result.output["reply_text"]
    assert "Gemini 预测示例" in result.output["reply_text"]
    assert added[0].state_key == "direct:11:gemini"
    assert '"provider": "gemini"' in added[0].payload_json

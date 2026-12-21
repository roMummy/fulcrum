"""Codex reset forecast plugin unit tests (fictional forecast payloads)."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.plugin_runtime.contracts import PluginExecutionContext, PluginExecutionRequest
from plugins.codex_reset import plugin, service


def _sample_payload(*, prob_24h: int = 17, prob_48h: int = 32, alert_id: str = "tweet-1",
                    last_reset_at: str = "2026-12-19T21:56:02.000Z",
                    alert_kind: str = "reset", alert_state: str = "confirmed") -> dict:
    return {
        "mode": "model",
        "updated_at": "2026-12-21T08:05:50.068Z",
        "confidence": "medium",
        "last_reset_at": last_reset_at,
        "age_days": 1.4,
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
            "pace": {"copy": {"zh": {"chip": "近期节奏 ≈ 每 6.3 天"}}},
        },
    }


def _config(**overrides):
    raw = {
        "daily_summary_enabled": False,
        "notification": True,
        "probability_alert_percent": 50,
        "probability_cooldown_hours": 6,
    }
    raw.update(overrides)
    return service.load_config(raw)


def test_snapshot_prefers_combined_reset_outlook():
    snap = service.snapshot_from_payload(_sample_payload())
    assert (snap.prob_24h, snap.prob_48h) == (17, 32)
    assert snap.range_24h == (7, 36)
    assert snap.range_48h == (17, 51)
    assert snap.probability_scope == "global_or_new_banked"
    assert snap.alert_id == "tweet-1"
    assert snap.alert_kind == "reset"
    assert snap.time_window_label == "3 AM - 6 AM"
    assert "6.3" in snap.pace_text


def test_command_reply_contains_probability_and_source(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(service, "fetch_forecast", lambda _cfg: _sample_payload())
    result = plugin.execute_message_action(None, PluginExecutionRequest(
        action="execute", config={}, payload={"content": "重置预测"}, context=None,
    ))
    text = result.output["reply_text"]
    assert "Codex 重置预测" in text
    assert "未来 24 小时：17%" in text
    assert "未来 48 小时：32%" in text
    assert "最近重置：" in text
    assert "重置" in text
    assert "来源：https://codex-reset.com/" in text


def test_initial_push_then_state_deduplicates_until_reset_changes():
    cfg = _config()
    snap = service.snapshot_from_payload(_sample_payload())
    morning = datetime(2026, 12, 21, 8, 0, 0)

    events, state = service.compute_events(snap, {}, cfg, now=morning)
    assert len(events) == 1 and "已开启 Codex 重置推送" in events[0]
    assert state["initialized"] is True
    assert state["last_alert_id"] == "tweet-1"
    assert state["last_reset_at"] == "2026-12-19T21:56:02.000Z"

    again, same_state = service.compute_events(snap, state, cfg, now=morning.replace(minute=5))
    assert again == []
    assert same_state == state

    changed = service.snapshot_from_payload(_sample_payload(
        alert_id="tweet-2", last_reset_at="2026-12-21T10:00:00.000Z",
    ))
    events, next_state = service.compute_events(changed, state, cfg, now=morning.replace(hour=10))
    assert len(events) == 1
    assert "Codex 已重置" in events[0]
    assert next_state["last_alert_id"] == "tweet-2"


def test_probability_alert_only_on_crossing_threshold():
    cfg = _config(probability_alert_percent=50)
    base = service.snapshot_from_payload(_sample_payload(prob_24h=20))
    _, state = service.compute_events(base, {}, cfg, now=datetime(2026, 12, 21, 8, 0, 0))
    assert state["prob_above"] is False

    high = service.snapshot_from_payload(_sample_payload(prob_24h=62, prob_48h=80))
    events, next_state = service.compute_events(high, state, cfg, now=datetime(2026, 12, 21, 8, 5, 0))
    assert len(events) == 1
    assert "概率预警" in events[0] and "62%" in events[0]
    assert next_state["prob_above"] is True

    repeat, _ = service.compute_events(high, next_state, cfg, now=datetime(2026, 12, 21, 8, 10, 0))
    assert repeat == []


def test_daily_summary_sent_once_per_day():
    cfg = _config(daily_summary_enabled=True, daily_summary_time="09:00")
    snap = service.snapshot_from_payload(_sample_payload())
    before = datetime(2026, 12, 21, 8, 59, 0)
    events, state = service.compute_events(snap, {}, cfg, now=before)
    assert len(events) == 1  # initial summary only; 09:00 not reached yet
    assert state["last_daily_date"] == ""

    due = datetime(2026, 12, 21, 9, 0, 0)
    events, state = service.compute_events(snap, state, cfg, now=due)
    assert len(events) == 1 and "每日 Codex 重置预测" in events[0]
    assert state["last_daily_date"] == "2026-12-21"

    later, state2 = service.compute_events(snap, state, cfg, now=datetime(2026, 12, 21, 10, 0, 0))
    assert later == []
    assert state2["last_daily_date"] == "2026-12-21"


def test_interval_schedule_is_declared_in_manifest():
    from app.services.plugin_manifest import parse_manifest, read_schedules

    path = Path(__file__).resolve().parents[1] / "plugins/codex_reset/config.toml"
    schedules, errors = read_schedules(parse_manifest(path.read_text(encoding="utf-8")))
    assert errors == []
    assert len(schedules) == 1
    item = schedules[0]
    assert (item.action, item.kind, item.interval_key, item.enabled_key) == (
        "codex_reset_poll", "interval", "poll_interval_seconds", "auto_push_enabled",
    )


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

    monkeypatch.setattr(service, "fetch_forecast", lambda _cfg: _sample_payload())
    monkeypatch.setattr(service, "now_shanghai", lambda: datetime(2026, 12, 21, 8, 0, 0))
    monkeypatch.setattr(service, "_resolve_target_conversations", lambda *a, **k: [conversation])
    monkeypatch.setattr(service, "_schedule_override_chatrooms", lambda *a, **k: set())
    monkeypatch.setattr(service, "_load_states", lambda *a, **k: ({}, {}))

    def fake_save(_db, _binding, updates, *_args):
        saved.update(updates)

    monkeypatch.setattr(service, "_save_states", fake_save)

    def fake_enqueue(_db, **kwargs):
        queued.update(kwargs)
        payloads = kwargs["payload_builder"](conversation, None)
        queued["payloads"] = payloads
        return {
            "job_ids": [101], "failed_targets": [],
            "pushed_conversation_ids": [11], "skipped_conversation_ids": [],
        }

    monkeypatch.setattr(service, "enqueue_outbound_jobs_by_conversation", fake_enqueue)
    context = PluginExecutionContext(tenant_id=1, binding_id=7, bot_id=3)
    request = PluginExecutionRequest(
        action=service.SCHEDULE_ACTION_KEY, config={},
        payload={}, context=context,
    )
    result = service.execute_scheduled_action(FakeDB(), request)
    assert result.ok and result.status == "completed"
    assert result.output["queued_conversation_count"] == 1
    assert queued["plugin_code"] == "codex_reset"
    assert "已开启 Codex 重置推送" in queued["payloads"][0]["content"]
    assert "17%" in queued["payloads"][0]["content"]
    assert saved[11]["initialized"] is True
    assert saved[11]["last_alert_id"] == "tweet-1"

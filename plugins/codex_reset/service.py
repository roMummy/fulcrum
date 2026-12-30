"""Codex/GPT and Gemini reset forecast polling and group push helpers.

Data sources:
- https://codex-reset.com (public forecast, timeline APIs)
- https://gemini-resets.com (public status/resets APIs, CC BY 4.0 attribution)
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.time import format_shanghai_time, now_shanghai
from app.models.entities import BotPlugin, Channel, Chatroom, Conversation, GroupPluginScope, PluginStateRecord
from app.services.outbound_batch import enqueue_outbound_jobs_by_conversation
from app.services.plugin_runtime.contracts import PluginExecutionRequest, PluginExecutionResult
from app.services.plugin_runtime.http_client import PluginHttpClient
from app.services.plugin_runtime.replies import standard_replies, text_reply
from app.services.plugin_scopes import plugin_group_conversation_enabled

PLUGIN_CODE = "codex_reset"
SCHEDULE_ACTION_KEY = "codex_reset_poll"
STATE_NAMESPACE = "codex_reset"
SUBSCRIPTION_NAMESPACE = "codex_reset_subscription"
DEFAULT_API_BASE_URL = "https://codex-reset.com"
DEFAULT_GEMINI_API_BASE_URL = "https://gemini-resets.com"
PROVIDER_CODEX = "codex"
PROVIDER_GEMINI = "gemini"
REPORT_TITLE = "Codex重置速报"
GEMINI_REPORT_TITLE = "Gemini重置速报"
GEMINI_SOURCE_URL = "https://gemini-resets.com/"
GEMINI_ATTRIBUTION = "数据来自 Gemini Resets（CC BY 4.0）"
REPORT_DIVIDER = "────────────"
CONFIDENCE_LABELS = {"low": "低", "medium": "中", "high": "高"}
WINDOW_LABEL_ZH = {
    "within an hour": "1 小时内",
    "within 30 minutes": "30 分钟内",
    "within a few hours": "几小时内",
    "later today": "今天晚些时候",
    "official hint — timing unspecified": "官方未公布具体时间",
}
CLOCK_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
TWEET_URL_RE = re.compile(r"https?://\S+")


@dataclass(frozen=True)
class CodexResetConfig:
    api_base_url: str
    request_timeout_seconds: int
    auto_push_enabled: bool
    poll_interval_seconds: int
    push_initial_summary: bool
    notify_events: bool
    notify_probability: bool
    probability_alert_percent: int
    probability_cooldown_hours: int
    daily_summary_enabled: bool
    daily_summary_time: tuple[int, int]
    include_source_link: bool
    translate_events: bool
    gemini_base_url: str = DEFAULT_GEMINI_API_BASE_URL
    gemini_auto_push_enabled: bool = True


@dataclass(frozen=True)
class ForecastSnapshot:
    updated_at: str
    probability_scope: str
    prob_24h: int
    prob_48h: int
    range_24h: tuple[int, int] | None
    range_48h: tuple[int, int] | None
    confidence: str
    last_reset_at: str
    age_days: float | None
    time_window_label: str
    time_window_timezone: str
    pace_text: str
    alert_id: str
    alert_kind: str
    alert_state: str
    alert_summary: str
    alert_url: str
    alert_at: str
    reset_count: int
    avg_interval_days: float | None
    timeline_events: tuple[dict[str, Any], ...]
    provider: str = PROVIDER_CODEX
    prob_week: int = 0
    forecast_by: str = ""
    forecast_days: int = 0
    active_watch: dict[str, Any] | None = None
    scheduled_reset: dict[str, Any] | None = None
    latest_reset_id: str = ""
    latest_reset_note: str = ""
    latest_reset_translation: str = ""


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    lowered = str(value).strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return default


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, min(number, maximum))


def _clock_time(value: Any, default: tuple[int, int]) -> tuple[int, int]:
    match = CLOCK_RE.match(str(value or "").strip())
    if not match:
        return default
    return int(match.group(1)), int(match.group(2))


def _api_base(value: Any, default: str = DEFAULT_API_BASE_URL) -> str:
    raw = str(value or default).strip().rstrip("/")
    match = re.match(r"^https?://[^/\s]+", raw)
    if not match:
        return default
    return raw


def load_config(raw: Mapping[str, Any] | None) -> CodexResetConfig:
    data = raw if isinstance(raw, Mapping) else {}
    return CodexResetConfig(
        api_base_url=_api_base(data.get("api_base_url")),
        request_timeout_seconds=_bounded_int(data.get("request_timeout_seconds"), 20, 5, 45),
        auto_push_enabled=_as_bool(data.get("auto_push_enabled"), True),
        poll_interval_seconds=_bounded_int(data.get("poll_interval_seconds"), 1800, 300, 7200),
        push_initial_summary=_as_bool(data.get("push_initial_summary"), True),
        notify_events=_as_bool(data.get("notify_events"), True),
        notify_probability=_as_bool(data.get("notify_probability"), True),
        probability_alert_percent=_bounded_int(data.get("probability_alert_percent"), 50, 10, 95),
        probability_cooldown_hours=_bounded_int(data.get("probability_cooldown_hours"), 6, 1, 72),
        daily_summary_enabled=_as_bool(data.get("daily_summary_enabled"), False),
        daily_summary_time=_clock_time(data.get("daily_summary_time"), (9, 0)),
        include_source_link=_as_bool(data.get("include_source_link"), True),
        translate_events=_as_bool(data.get("translate_events"), True),
        gemini_base_url=_api_base(data.get("gemini_base_url"), DEFAULT_GEMINI_API_BASE_URL),
        gemini_auto_push_enabled=_as_bool(data.get("gemini_auto_push_enabled"), True),
    )


def _fetch_json(config: CodexResetConfig, path: str, *, timeout_seconds: int | None = None) -> dict[str, Any]:
    timeout = timeout_seconds or config.request_timeout_seconds
    client = PluginHttpClient()
    response = client.request(
        "GET",
        f"{config.api_base_url}{path}",
        headers={"User-Agent": "fulcrum/1.0", "Accept": "application/json"},
        connect_timeout_seconds=min(6, timeout),
        total_timeout_seconds=timeout,
        max_response_bytes=3 * 1024 * 1024,
        retry_count=1,
    )
    if not 200 <= response.status_code < 300:
        raise ValueError(f"预测接口返回 HTTP {response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("预测接口响应不是 JSON 对象")
    return payload


def fetch_forecast(config: CodexResetConfig) -> dict[str, Any]:
    return _fetch_json(config, "/api/forecast")


def fetch_timeline(config: CodexResetConfig) -> dict[str, Any]:
    return _fetch_json(config, "/api/timeline", timeout_seconds=min(12, config.request_timeout_seconds))


def fetch_snapshot(config: CodexResetConfig) -> ForecastSnapshot:
    """Fetch forecast first, then timeline (timeline failure only drops optional details)."""
    forecast = fetch_forecast(config)
    timeline: dict[str, Any] = {}
    try:
        timeline = fetch_timeline(config)
    except Exception:  # noqa: BLE001 - forecast remains usable without timeline
        timeline = {}
    return snapshot_from_payload(forecast, timeline)


def _percent_int(value: Any) -> int | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if 0 <= number <= 1:
        number *= 100
    return max(0, min(100, int(round(number))))


def _probability(probs: Mapping[str, Any], key: str) -> int:
    for field in (f"rounded_{key}", f"model_{key}"):
        if probs.get(field) is not None:
            value = _percent_int(probs.get(field))
            if value is not None:
                return value
    value = _percent_int(probs.get(f"raw_{key}"))
    return value if value is not None else 0


def _probability_range(probs: Mapping[str, Any], key: str) -> tuple[int, int] | None:
    raw = probs.get(f"range_{key}")
    if not isinstance(raw, Mapping):
        return None
    lower = _percent_int(raw.get("lower"))
    upper = _percent_int(raw.get("upper"))
    if lower is None or upper is None:
        return None
    return min(lower, upper), max(lower, upper)


def _timeline_events(timeline: Mapping[str, Any] | None) -> tuple[dict[str, Any], ...]:
    raw_events = timeline.get("events") if isinstance(timeline, Mapping) else None
    if not isinstance(raw_events, list):
        return ()
    events = [dict(item) for item in raw_events if isinstance(item, Mapping) and item.get("id")]
    events.sort(
        key=lambda item: str(item.get("announced_at") or item.get("date") or ""),
        reverse=True,
    )
    return tuple(events)


def snapshot_from_payload(
    payload: Mapping[str, Any],
    timeline: Mapping[str, Any] | None = None,
) -> ForecastSnapshot:
    outlook = payload.get("reset_outlook") if isinstance(payload.get("reset_outlook"), Mapping) else {}
    outlook_probs = outlook.get("probabilities") if isinstance(outlook.get("probabilities"), Mapping) else {}
    top_probs = payload.get("probabilities") if isinstance(payload.get("probabilities"), Mapping) else {}
    probs = outlook_probs or top_probs
    scope = "global_or_new_banked" if outlook_probs else "global"

    time_window = payload.get("time_window") if isinstance(payload.get("time_window"), Mapping) else {}
    if not time_window and isinstance(outlook.get("time_window"), Mapping):
        time_window = outlook.get("time_window")
    alert = payload.get("latest_alert") if isinstance(payload.get("latest_alert"), Mapping) else {}

    pace_text = ""
    pace_days: float | None = None
    pace = outlook.get("pace") if isinstance(outlook.get("pace"), Mapping) else {}
    try:
        if pace.get("days") is not None:
            pace_days = float(pace.get("days"))
    except (TypeError, ValueError):
        pace_days = None
    pace_copy = ((pace.get("copy") or {}).get("zh") or {}) if isinstance(pace.get("copy"), Mapping) else {}
    if isinstance(pace_copy, Mapping):
        pace_text = str(pace_copy.get("value") or pace_copy.get("chip") or "").strip()
    if not pace_text and pace_days:
        pace_text = f"~{pace_days:.1f}d"

    age_days: float | None = None
    try:
        if payload.get("age_days") is not None:
            age_days = float(payload.get("age_days"))
    except (TypeError, ValueError):
        age_days = None

    events = _timeline_events(timeline)
    stats = timeline.get("stats") if isinstance(timeline, Mapping) and isinstance(timeline.get("stats"), Mapping) else {}
    reset_count = 0
    try:
        reset_count = int(stats.get("reset") or 0)
    except (TypeError, ValueError):
        reset_count = 0
    if reset_count <= 0:
        reset_count = sum(1 for event in events if str(event.get("type") or "").lower() == "reset")

    return ForecastSnapshot(
        updated_at=str(payload.get("updated_at") or outlook.get("updated_at") or ""),
        probability_scope=scope,
        prob_24h=_probability(probs, "24h"),
        prob_48h=_probability(probs, "48h"),
        range_24h=_probability_range(probs, "24h"),
        range_48h=_probability_range(probs, "48h"),
        confidence=str(payload.get("confidence") or "").strip(),
        last_reset_at=str(payload.get("last_reset_at") or alert.get("source_at") or ""),
        age_days=age_days,
        time_window_label=str(time_window.get("label") or "").strip(),
        time_window_timezone=str(time_window.get("timezone") or "").strip(),
        pace_text=pace_text,
        alert_id=str(alert.get("id") or "").strip(),
        alert_kind=str(alert.get("kind") or "").strip().lower(),
        alert_state=str(alert.get("state") or "").strip().lower(),
        alert_summary=str(alert.get("summary") or "").strip(),
        alert_url=str(alert.get("url") or "").strip(),
        alert_at=str(alert.get("source_at") or alert.get("confirmed_at") or "").strip(),
        reset_count=reset_count,
        avg_interval_days=pace_days,
        timeline_events=events,
    )


def _fetch_gemini_json(config: CodexResetConfig, path: str, *, timeout_seconds: int | None = None) -> dict[str, Any]:
    timeout = timeout_seconds or config.request_timeout_seconds
    client = PluginHttpClient()
    response = client.request(
        "GET",
        f"{config.gemini_base_url}{path}",
        headers={"User-Agent": "fulcrum/1.0", "Accept": "application/json"},
        connect_timeout_seconds=min(6, timeout),
        total_timeout_seconds=timeout,
        max_response_bytes=3 * 1024 * 1024,
        retry_count=1,
    )
    if not 200 <= response.status_code < 300:
        raise ValueError(f"Gemini 预测接口返回 HTTP {response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Gemini 预测接口响应不是 JSON 对象")
    return payload


def fetch_gemini_status(config: CodexResetConfig) -> dict[str, Any]:
    return _fetch_gemini_json(config, "/api/v1/status?locale=zh-CN")


def fetch_gemini_resets(config: CodexResetConfig) -> dict[str, Any]:
    return _fetch_gemini_json(
        config,
        "/api/v1/resets?kind=all&limit=50",
        timeout_seconds=min(12, config.request_timeout_seconds),
    )


def fetch_gemini_snapshot(config: CodexResetConfig) -> ForecastSnapshot:
    """Fetch Gemini status first, then resets (resets failure only drops timeline details)."""
    status = fetch_gemini_status(config)
    resets: dict[str, Any] = {}
    try:
        resets = fetch_gemini_resets(config)
    except Exception:  # noqa: BLE001 - status remains usable without event history
        resets = {}
    return snapshot_from_gemini_payload(status, resets)


def _normalize_gemini_events(resets_payload: Mapping[str, Any] | None) -> tuple[dict[str, Any], ...]:
    if not isinstance(resets_payload, Mapping):
        return ()
    raw_items = resets_payload.get("data")
    if not isinstance(raw_items, list):
        raw_items = resets_payload.get("events")
    if not isinstance(raw_items, list):
        return ()
    events: list[dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, Mapping) or not item.get("id"):
            continue
        kind = str(item.get("kind") or "reset").strip().lower()
        reset_type = str(item.get("reset_type") or "").strip().lower()
        source = item.get("source") if isinstance(item.get("source"), Mapping) else {}
        events.append({
            "id": str(item.get("id") or ""),
            "type": "reset" if kind == "reset" else "policy",
            "reset_kind": reset_type,
            "summary": str(item.get("text") or "").strip(),
            "announced_at": str(item.get("announced_at") or item.get("date") or "").strip(),
            "effective_at": None,
            "official_window": None,
            "announcement_state": "announced",
            "observation_result": "reset_observed" if kind == "reset" else "",
            "confirmed": kind == "reset",
            "url": str(source.get("url") or item.get("url") or "").strip(),
            "scope": str(item.get("scope") or "").strip(),
            "verification": str(item.get("verification") or "").strip(),
            "usable_until": item.get("usable_until"),
        })
    events.sort(key=lambda item: str(item.get("announced_at") or ""), reverse=True)
    return tuple(events)


def _gemini_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def snapshot_from_gemini_payload(
    status_payload: Mapping[str, Any],
    resets_payload: Mapping[str, Any] | None = None,
) -> ForecastSnapshot:
    data = status_payload.get("data") if isinstance(status_payload.get("data"), Mapping) else status_payload
    meta = status_payload.get("meta") if isinstance(status_payload.get("meta"), Mapping) else {}
    forecast = data.get("forecast") if isinstance(data.get("forecast"), Mapping) else {}
    latest = data.get("latest_reset") if isinstance(data.get("latest_reset"), Mapping) else {}
    stats = data.get("stats") if isinstance(data.get("stats"), Mapping) else {}
    events = _normalize_gemini_events(resets_payload)
    latest_id = str(latest.get("id") or "").strip()
    if latest_id and not any(str(item.get("id")) == latest_id for item in events):
        source = latest.get("source") if isinstance(latest.get("source"), Mapping) else {}
        kind = str(latest.get("kind") or "reset").strip().lower()
        reset_type = str(latest.get("reset_type") or "").strip().lower()
        events = ({
            "id": latest_id,
            "type": "reset" if kind == "reset" else "policy",
            "reset_kind": reset_type,
            "summary": str(latest.get("text") or "").strip(),
            "announced_at": str(latest.get("announced_at") or "").strip(),
            "effective_at": None,
            "official_window": None,
            "announcement_state": "announced",
            "observation_result": "reset_observed" if kind == "reset" else "",
            "confirmed": kind == "reset",
            "url": str(source.get("url") or "").strip(),
            "scope": str(latest.get("scope") or "").strip(),
            "verification": str(latest.get("verification") or "").strip(),
            "usable_until": latest.get("usable_until"),
        },) + events
    claim = _percent_int(forecast.get("claim"))
    try:
        forecast_days = int(forecast.get("days") or 0)
    except (TypeError, ValueError):
        forecast_days = 0
    reset_count = 0
    try:
        reset_count = int(stats.get("total") or 0)
    except (TypeError, ValueError):
        reset_count = 0
    if reset_count <= 0:
        reset_count = sum(1 for item in events if item.get("type") == "reset")
    active_watch = data.get("active_watch") if isinstance(data.get("active_watch"), Mapping) else None
    scheduled_reset = data.get("scheduled_reset") if isinstance(data.get("scheduled_reset"), Mapping) else None
    return ForecastSnapshot(
        updated_at=str(data.get("checked_at") or meta.get("generated_at") or "").strip(),
        probability_scope="gemini_week",
        prob_24h=0,
        prob_48h=0,
        range_24h=None,
        range_48h=None,
        confidence="",
        last_reset_at=str(latest.get("announced_at") or stats.get("last_reset_at") or "").strip(),
        age_days=_gemini_float(stats.get("days_since_last")),
        time_window_label="",
        time_window_timezone="",
        pace_text="",
        alert_id="",
        alert_kind="",
        alert_state="",
        alert_summary="",
        alert_url="",
        alert_at="",
        reset_count=reset_count,
        avg_interval_days=_gemini_float(stats.get("avg_interval_days")),
        timeline_events=events,
        provider=PROVIDER_GEMINI,
        prob_week=claim if claim is not None else 0,
        forecast_by=str(forecast.get("by") or "").strip(),
        forecast_days=forecast_days,
        active_watch=dict(active_watch) if active_watch else None,
        scheduled_reset=dict(scheduled_reset) if scheduled_reset else None,
        latest_reset_id=latest_id,
        latest_reset_note=str(latest.get("text") or "").strip(),
        latest_reset_translation=str(latest.get("localized_text") or "").strip(),
    )


def _snapshot_probability(snap: ForecastSnapshot) -> int:
    return snap.prob_week if snap.provider == PROVIDER_GEMINI else snap.prob_24h


def _snapshot_title(snap: ForecastSnapshot) -> str:
    return GEMINI_REPORT_TITLE if snap.provider == PROVIDER_GEMINI else REPORT_TITLE


def _full_time(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return "—"
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(ZoneInfo("Asia/Shanghai"))
        return parsed.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        rendered = format_shanghai_time(text)
        return rendered[:16] if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}", rendered) else rendered


def _short_time(value: str) -> str:
    full = _full_time(value)
    return full[5:] if re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}", full) else full


def _probability_range_text(value: tuple[int, int] | None) -> str:
    if not value:
        return ""
    return f"（区间 {value[0]}%–{value[1]}%）"


def _reset_summary(snap: ForecastSnapshot) -> str:
    if not snap.last_reset_at:
        return ""
    text = _short_time(snap.last_reset_at)
    if snap.age_days is not None:
        text += f"，{snap.age_days:.1f} 天前"
    return text


def _stats_line(snap: ForecastSnapshot) -> str:
    count = f"累计 {snap.reset_count} 次" if snap.reset_count else "累计 — 次"
    since = f"距上次 {snap.age_days:.1f} 天" if snap.age_days is not None else "距上次 — 天"
    avg = f"平均间隔 {snap.avg_interval_days:.1f} 天" if snap.avg_interval_days else "平均间隔 — 天"
    return f"📊 {count} · {since} · {avg}"


def _readable_tweet(text: Any) -> str:
    cleaned = TWEET_URL_RE.sub("", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _planned_time(event: Mapping[str, Any]) -> str:
    if event.get("effective_at"):
        return _full_time(event.get("effective_at"))
    window = event.get("official_window")
    if isinstance(window, Mapping):
        if window.get("target_at"):
            return _full_time(window.get("target_at"))
        start = window.get("start_at")
        end = window.get("end_at")
        if start and end:
            return f"{_full_time(start)} ~ {_full_time(end)}"
        if start:
            return _full_time(start)
        label = str(window.get("label") or "").strip()
        if label:
            return WINDOW_LABEL_ZH.get(label.lower(), label)
    return "未公布"


def _event_type_label(event: Mapping[str, Any]) -> str:
    reset_kind = str(event.get("reset_kind") or "").lower()
    event_type = str(event.get("type") or "").lower()
    if reset_kind == "banked" or event_type == "credits":
        return "存储重置"
    if reset_kind == "hard":
        return "硬重置"
    if event_type == "reset":
        return "常规额度重置"
    return "重置提醒"


def _event_section(event: Mapping[str, Any], snap: ForecastSnapshot) -> tuple[str, str]:
    reset_kind = str(event.get("reset_kind") or "").lower()
    event_type = str(event.get("type") or "").lower()
    announcement_state = str(event.get("announcement_state") or "").lower()
    observation = str(event.get("observation_result") or "").lower()
    confirmed = bool(event.get("confirmed")) or snap.alert_state == "confirmed"
    if reset_kind == "banked" or event_type == "credits":
        return "🎟️", "存储重置"
    if announcement_state == "announced":
        if observation in {"reset_observed", "reset_confirmed"} or confirmed:
            return "✅", "重置已确认"
        return "📅", "重置预告"
    if event_type == "reset":
        if observation in {"reset_observed", "reset_confirmed"} or confirmed:
            return "✅", "重置已确认"
        if snap.alert_kind in {"signal", "strong_signal", "hint"}:
            return "⚠️", "重置信号"
        return "📡", "重置新信号"
    return "📡", "重置新信号"


def _event_status(event: Mapping[str, Any], snap: ForecastSnapshot, section: str) -> str:
    observation = str(event.get("observation_result") or "").lower()
    announcement_state = str(event.get("announcement_state") or "").lower()
    confirmed = bool(event.get("confirmed")) or snap.alert_state == "confirmed"
    if section == "重置预告":
        return "官方已公告，尚未执行"
    if section == "重置已确认":
        if observation.startswith("reset_observed") and not confirmed:
            return "已观测到重置，等待官方确认"
        return "官方已确认，已执行"
    if section == "存储重置":
        if observation in {"banked_observed", "available", "granted"}:
            return "存储重置已到账"
        return "官方已公告存储重置，是否到账以账号用量页为准"
    if section == "重置信号":
        return "官方释放强信号，尚未公布具体时间"
    if announcement_state == "announced":
        return "官方已公告，尚未执行"
    if confirmed:
        return "官方已确认，已执行"
    return "官方已公告"


def _gemini_event_section(event: Mapping[str, Any]) -> tuple[str, str, str]:
    kind = str(event.get("type") or "reset").lower()
    reset_type = str(event.get("reset_kind") or "").lower()
    if kind != "reset":
        return "📜", "限额政策", "限额政策"
    if reset_type == "banked":
        return "🎟️", "备用重置", "备用重置"
    if reset_type == "partial":
        return "📡", "部分重置", "部分重置"
    return "✅", "全量重置", "全量重置"


def _gemini_event_report(event: Mapping[str, Any], snap: ForecastSnapshot, config: CodexResetConfig, translation: str = "") -> str:
    icon, section, type_label = _gemini_event_section(event)
    original = _readable_tweet(event.get("summary")) or snap.latest_reset_note or "—"
    announced_at = event.get("announced_at") or snap.last_reset_at
    verification = str(event.get("verification") or "").lower()
    if str(event.get("type") or "reset").lower() != "reset":
        status_text = "官方已公布限额政策变更"
    elif verification == "provisional":
        status_text = "官方已公告，生效以账号用量页为准"
    else:
        status_text = "官方已公告并重置配额"
    lines = [
        GEMINI_REPORT_TITLE,
        REPORT_DIVIDER,
        f"{icon} {section}",
        f"🕐 公告时间 {_full_time(announced_at)}",
        f"🔄 类型：{type_label}",
        f"📝 原文 {original}",
    ]
    if translation:
        lines.append(f"💬 译文 {translation}")
    scope = str(event.get("scope") or "").strip()
    if scope:
        lines.append(f"👥 适用范围 {scope}")
    lines.append(f"ℹ️ {status_text}")
    lines.append(_stats_line(snap))
    if config.include_source_link:
        lines.append(f"🔗 {event.get('url') or GEMINI_SOURCE_URL}")
        lines.append(f"ℹ️ {GEMINI_ATTRIBUTION}")
    return "\n".join(lines)


def _event_report(event: Mapping[str, Any], snap: ForecastSnapshot, config: CodexResetConfig, translation: str = "") -> str:
    if snap.provider == PROVIDER_GEMINI:
        return _gemini_event_report(event, snap, config, translation)
    icon, section = _event_section(event, snap)
    original = _readable_tweet(event.get("summary")) or snap.alert_summary or "—"
    announced_at = event.get("announced_at") or event.get("date") or snap.alert_at or snap.last_reset_at
    lines = [
        REPORT_TITLE,
        REPORT_DIVIDER,
        f"{icon} {section}",
        f"🕐 公告时间 {_full_time(announced_at)}",
        f"⏳ 计划时间 {_planned_time(event)}",
        f"🔄 类型：{_event_type_label(event)}",
        f"📝 原文 {original}",
    ]
    if translation:
        lines.append(f"💬 译文 {translation}")
    lines.append(f"ℹ️ {_event_status(event, snap, section)}")
    lines.append(_stats_line(snap))
    return "\n".join(lines)


def format_gemini_report(
    snap: ForecastSnapshot,
    config: CodexResetConfig,
    *,
    heading: str = "📅 重置预测",
    intro: str = "",
) -> str:
    lines = [GEMINI_REPORT_TITLE, REPORT_DIVIDER]
    if intro:
        lines.append(intro)
    lines.extend([
        heading,
        f"🔮 未来 7 天重置概率：{snap.prob_week}%",
    ])
    if snap.forecast_by:
        lines.append(f"⏳ 预测截止 {_full_time(snap.forecast_by)}")
    reset_text = _reset_summary(snap)
    if reset_text:
        lines.append(f"📝 最近重置 {reset_text}")
    watch = snap.active_watch if isinstance(snap.active_watch, Mapping) else None
    if watch:
        level = str(watch.get("level") or "").lower()
        level_text = {"elevated": "关注", "strong": "强信号"}.get(level, level or "观察中")
        reset_type = str(watch.get("reset_type") or "").lower()
        type_text = {"full": "全量重置", "banked": "备用重置"}.get(reset_type, reset_type or "重置")
        watch_line = f"👀 活跃观察：{level_text} · {type_text}"
        if watch.get("expires_at"):
            watch_line += f" · 有效至 {_full_time(watch.get('expires_at'))}"
        lines.append(watch_line)
    scheduled = snap.scheduled_reset if isinstance(snap.scheduled_reset, Mapping) else None
    if scheduled:
        reset_type = str(scheduled.get("reset_type") or "").lower()
        type_text = {"full": "全量重置", "banked": "备用重置"}.get(reset_type, reset_type or "重置")
        status = str(scheduled.get("status") or "").lower()
        status_text = {"pending": "待确认", "awaiting_confirmation": "等待确认"}.get(status, status or "已公告")
        lines.append(f"📅 已公告计划：{_full_time(scheduled.get('scheduled_for'))} · {type_text}（{status_text}）")
    lines.append(_stats_line(snap))
    if snap.updated_at:
        lines.append(f"🕐 数据更新 {_short_time(snap.updated_at)}")
    if config.include_source_link:
        lines.append(f"🔗 {GEMINI_SOURCE_URL}")
        lines.append(f"ℹ️ {GEMINI_ATTRIBUTION}")
    return "\n".join(lines)


def format_forecast_report(
    snap: ForecastSnapshot,
    config: CodexResetConfig,
    *,
    heading: str = "📅 重置预测",
    intro: str = "",
) -> str:
    if snap.provider == PROVIDER_GEMINI:
        return format_gemini_report(snap, config, heading=heading, intro=intro)
    lines = [REPORT_TITLE, REPORT_DIVIDER]
    if intro:
        lines.append(intro)
    lines.extend([
        heading,
        f"🔮 24 小时重置概率：{snap.prob_24h}%{_probability_range_text(snap.range_24h)}",
        f"🔮 48 小时重置概率：{snap.prob_48h}%{_probability_range_text(snap.range_48h)}",
    ])
    reset_text = _reset_summary(snap)
    if reset_text:
        lines.append(f"📝 最近重置 {reset_text}")
    if snap.time_window_label:
        tz = f"（{snap.time_window_timezone}）" if snap.time_window_timezone else ""
        lines.append(f"⏳ 常见时段 {snap.time_window_label}{tz}")
    if snap.confidence:
        lines.append(f"ℹ️ 模型置信度：{CONFIDENCE_LABELS.get(snap.confidence.lower(), snap.confidence)}")
    if snap.pace_text:
        lines.append(f"🔄 近期节奏 {snap.pace_text}")
    lines.append(_stats_line(snap))
    if snap.updated_at:
        lines.append(f"🕐 数据更新 {_short_time(snap.updated_at)}")
    if config.include_source_link:
        lines.append("🔗 https://codex-reset.com/")
    return "\n".join(lines)


def format_snapshot_text(
    snap: ForecastSnapshot,
    config: CodexResetConfig,
    *,
    title: str = REPORT_TITLE,
    include_title: bool = True,
) -> str:
    return format_forecast_report(snap, config, heading="📅 重置预测")


def _at_or_after(now, clock: tuple[int, int]) -> bool:
    return (now.hour, now.minute) >= clock


def _event_by_id(snap: ForecastSnapshot, event_id: str) -> Mapping[str, Any] | None:
    if not event_id:
        return None
    for event in snap.timeline_events:
        if str(event.get("id") or "") == event_id:
            return event
    return None


def _pseudo_event(snap: ForecastSnapshot) -> dict[str, Any]:
    reset_kind = "banked" if snap.alert_kind in {"banked", "banked_reset"} else ""
    confirmed = snap.alert_state == "confirmed"
    return {
        "id": snap.alert_id,
        "type": "credits" if reset_kind else "reset",
        "summary": snap.alert_summary,
        "announced_at": snap.alert_at,
        "effective_at": None,
        "official_window": None,
        "reset_kind": reset_kind,
        "announcement_state": "announced" if not confirmed else "none",
        "observation_result": "reset_observed" if confirmed and not reset_kind else "",
        "confirmed": confirmed,
        "url": snap.alert_url,
    }


def _translate_event(
    db: Session | None,
    context,
    text: str,
    config: CodexResetConfig,
    *,
    provider: str = PROVIDER_CODEX,
) -> str:
    cleaned = _readable_tweet(text)
    if not config.translate_events or not cleaned or db is None:
        return ""
    try:
        from app.services import ai_dispatch
        from app.services.plugin_runtime.text_generation import PluginTextGenerationClient

        setting = ai_dispatch.get_ai_setting(db)
        if not ai_dispatch.is_ai_ready(setting):
            return ""
        model = ai_dispatch.snapshot_setting(setting)
        client = PluginTextGenerationClient(
            api_base=model.api_base, model=model.model, api_key=model.api_key,
        )
        tenant_id = getattr(context, "tenant_id", 0) or 0
        binding_id = getattr(context, "binding_id", 0) or 0
        product_label = "Gemini 配额重置" if provider == PROVIDER_GEMINI else "Codex/GPT 重置"
        generated = client.generate(
            user_prompt=f"请把下面这条关于 {product_label} 的推文翻译成简洁自然的中文，只输出译文，不要解释：\n{cleaned[:1200]}",
            system_prompt="你是翻译助手，只输出中文译文；保留产品名、数字和时间，不要添加评论。",
            user_id=f"tenant-{tenant_id}:binding-{binding_id}:{provider}-reset",
            timeout_seconds=min(15, config.request_timeout_seconds),
            temperature=0.1,
            max_tokens=300,
        )
        translated = re.sub(r"\s+", " ", str(generated.text or "")).strip().strip('"“”')
        translated = re.sub(r"^(译文|翻译)[:：]\s*", "", translated).strip()
        return translated
    except Exception:  # noqa: BLE001 - translation is optional; keep the original tweet
        return ""


def _gemini_watch_key(watch: Mapping[str, Any] | None) -> str:
    if not isinstance(watch, Mapping):
        return ""
    return "|".join(str(watch.get(key) or "") for key in ("level", "reset_type", "expires_at", "tweet_id"))


def _gemini_schedule_key(scheduled: Mapping[str, Any] | None) -> str:
    if not isinstance(scheduled, Mapping):
        return ""
    return "|".join(str(scheduled.get(key) or "") for key in ("scheduled_for", "reset_type", "status", "tweet_id"))


def _gemini_notice(snap: ForecastSnapshot, item: Mapping[str, Any], config: CodexResetConfig, *, kind: str) -> str:
    reset_type = str(item.get("reset_type") or "").lower()
    type_text = {"full": "全量重置", "banked": "备用重置"}.get(reset_type, reset_type or "重置")
    lines = [GEMINI_REPORT_TITLE, REPORT_DIVIDER]
    if kind == "scheduled":
        status = str(item.get("status") or "").lower()
        status_text = {"pending": "待确认", "awaiting_confirmation": "等待确认"}.get(status, status or "已公告")
        lines.extend([
            "📅 重置计划公告",
            f"⏳ 计划时间 {_full_time(item.get('scheduled_for'))}",
            f"🔄 类型：{type_text}",
            f"ℹ️ 状态：{status_text}",
        ])
        source_url = str(item.get("tweet_url") or GEMINI_SOURCE_URL)
    else:
        level = str(item.get("level") or "").lower()
        level_text = {"elevated": "关注", "strong": "强信号"}.get(level, level or "观察中")
        lines.extend([
            "👀 活跃观察",
            f"📡 信号强度：{level_text}",
            f"🔄 类型：{type_text}",
        ])
        if item.get("expires_at"):
            lines.append(f"⏳ 有效至 {_full_time(item.get('expires_at'))}")
        source_url = str(item.get("tweet_url") or GEMINI_SOURCE_URL)
    text = _readable_tweet(item.get("text"))
    if text:
        lines.append(f"📝 原文 {text}")
    lines.append(_stats_line(snap))
    if config.include_source_link:
        lines.append(f"🔗 {source_url}")
        lines.append(f"ℹ️ {GEMINI_ATTRIBUTION}")
    return "\n".join(lines)


def compute_events(
    snap: ForecastSnapshot,
    state: Mapping[str, Any] | None,
    config: CodexResetConfig,
    *,
    now=None,
    translator: Callable[[str], str] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Calculate push messages and next per-group state from a forecast snapshot."""
    current = now or now_shanghai()
    previous = dict(state) if isinstance(state, Mapping) else {}
    initialized = bool(previous.get("initialized"))
    threshold = config.probability_alert_percent
    headline_prob = _snapshot_probability(snap)
    above = headline_prob >= threshold
    now_ts = current.timestamp()
    today = current.strftime("%Y-%m-%d")
    headline = snap.timeline_events[0] if snap.timeline_events else None
    headline_id = str(headline.get("id") or "") if headline else ""
    is_gemini = snap.provider == PROVIDER_GEMINI
    provider_label = "Gemini" if is_gemini else "Codex"
    watch = snap.active_watch if isinstance(snap.active_watch, Mapping) else None
    scheduled = snap.scheduled_reset if isinstance(snap.scheduled_reset, Mapping) else None
    watch_key = _gemini_watch_key(watch)
    schedule_key = _gemini_schedule_key(scheduled)

    next_state: dict[str, Any] = {
        "initialized": True,
        "last_alert_id": snap.alert_id or str(previous.get("last_alert_id") or ""),
        "last_alert_state": snap.alert_state or str(previous.get("last_alert_state") or ""),
        "last_reset_at": snap.last_reset_at or str(previous.get("last_reset_at") or ""),
        "last_event_id": headline_id or str(previous.get("last_event_id") or ""),
        "prob_above": above,
        "last_prob_alert_at": float(previous.get("last_prob_alert_at") or 0),
        "last_daily_date": str(previous.get("last_daily_date") or ""),
        "last_watch_key": str(previous.get("last_watch_key") or ""),
        "last_schedule_key": str(previous.get("last_schedule_key") or ""),
    }
    events: list[str] = []

    if not initialized:
        if config.push_initial_summary:
            events.append(
                format_forecast_report(snap, config, heading="📅 重置预测", intro=f"已开启 {provider_label} 重置推送")
            )
        if above:
            next_state["last_prob_alert_at"] = now_ts
        if config.daily_summary_enabled and _at_or_after(current, config.daily_summary_time):
            next_state["last_daily_date"] = today
        return events, next_state

    event_changed = bool(headline_id) and headline_id != str(previous.get("last_event_id") or "")
    alert_changed = bool(snap.alert_id) and (
        snap.alert_id != str(previous.get("last_alert_id") or "")
        or snap.alert_state != str(previous.get("last_alert_state") or "")
    )
    reset_changed = bool(snap.last_reset_at) and snap.last_reset_at != str(previous.get("last_reset_at") or "")
    if config.notify_events and (event_changed or alert_changed or reset_changed):
        if event_changed and headline:
            report_event: Mapping[str, Any] = headline
        elif snap.alert_id:
            report_event = _event_by_id(snap, snap.alert_id) or _pseudo_event(snap)
        else:
            report_event = {
                "id": "reset", "type": "reset", "summary": "",
                "announced_at": snap.last_reset_at, "confirmed": True,
                "observation_result": "reset_observed", "reset_kind": "",
            }
        translation = ""
        if translator is not None:
            original = _readable_tweet(report_event.get("summary")) or snap.alert_summary
            if original:
                translation = translator(original)
        if (
            is_gemini
            and not translation
            and snap.latest_reset_translation
            and str(report_event.get("id") or "") == snap.latest_reset_id
        ):
            translation = snap.latest_reset_translation
        events.append(_event_report(report_event, snap, config, translation))

    if is_gemini and config.notify_events:
        if scheduled and schedule_key and schedule_key != str(previous.get("last_schedule_key") or ""):
            events.append(_gemini_notice(snap, scheduled, config, kind="scheduled"))
            next_state["last_schedule_key"] = schedule_key
        if watch and watch_key and watch_key != str(previous.get("last_watch_key") or ""):
            events.append(_gemini_notice(snap, watch, config, kind="watch"))
            next_state["last_watch_key"] = watch_key

    previous_above = bool(previous.get("prob_above"))
    if config.notify_probability and above and not previous_above:
        last_alert_at = float(previous.get("last_prob_alert_at") or 0)
        if now_ts - last_alert_at >= config.probability_cooldown_hours * 3600:
            if is_gemini:
                lines = [
                    GEMINI_REPORT_TITLE, REPORT_DIVIDER, "⚡ 概率预警",
                    f"🔮 未来 7 天重置概率升到 {snap.prob_week}%（阈值 {threshold}%）",
                ]
                if snap.forecast_by:
                    lines.append(f"⏳ 预测截止 {_full_time(snap.forecast_by)}")
            else:
                lines = [
                    REPORT_TITLE, REPORT_DIVIDER, "⚡ 概率预警",
                    f"🔮 未来 24 小时重置概率升到 {snap.prob_24h}%（阈值 {threshold}%）",
                    f"🔮 未来 48 小时：{snap.prob_48h}%",
                ]
            reset_text = _reset_summary(snap)
            if reset_text:
                lines.append(f"📝 最近重置 {reset_text}")
            lines.append(_stats_line(snap))
            if config.include_source_link:
                lines.append(f"🔗 {GEMINI_SOURCE_URL}" if is_gemini else "🔗 https://codex-reset.com/")
                if is_gemini:
                    lines.append(f"ℹ️ {GEMINI_ATTRIBUTION}")
            events.append("\n".join(lines))
            next_state["last_prob_alert_at"] = now_ts

    if (
        config.daily_summary_enabled
        and _at_or_after(current, config.daily_summary_time)
        and next_state["last_daily_date"] != today
    ):
        events.append(format_forecast_report(snap, config, heading="📅 每日预测"))
        next_state["last_daily_date"] = today

    return events, next_state


def _state_key(conversation: Conversation, provider: str = PROVIDER_CODEX) -> str:
    raw = f"{conversation.channel_id}:{conversation.external_id}".encode("utf-8")
    prefix = "direct" if str(getattr(conversation, "chat_type", "") or "").strip().lower() == "direct" else "group"
    base = prefix + ":" + hashlib.sha256(raw).hexdigest()[:32]
    return f"gemini:{base}" if provider == PROVIDER_GEMINI else base


def _subscription_key(conversation: Conversation, provider: str = PROVIDER_CODEX) -> str:
    suffix = ":gemini" if provider == PROVIDER_GEMINI else ""
    return f"direct:{int(conversation.id)}{suffix}"


def _normalize_provider(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"gemini", "google", "agy", "antigravity"}:
        return PROVIDER_GEMINI
    return PROVIDER_CODEX


def resolve_provider(payload: Mapping[str, Any] | None) -> str:
    """Detect target provider from command name, command args or message content."""
    data = payload if isinstance(payload, Mapping) else {}
    command_name = str(data.get("command_name") or "").strip().lstrip("/#").lower()
    command_args = str(data.get("command_args") or "").strip().lower()
    content = str(data.get("content") or data.get("message_text") or "").strip().lower()
    tokens = {token.strip().lstrip("/#") for token in re.split(r"\s+", content) if token.strip()}
    args_tokens = {token.strip() for token in re.split(r"\s+", command_args) if token.strip()}
    if "gemini" in command_name or "gemini" in tokens or "gemini" in args_tokens:
        return PROVIDER_GEMINI
    return PROVIDER_CODEX


def resolve_operation(payload: Mapping[str, Any] | None) -> str:
    """Map the matched command to subscribe / unsubscribe / query."""
    data = payload if isinstance(payload, Mapping) else {}
    name = str(data.get("command_name") or "").strip().lstrip("/#")
    content = str(data.get("content") or data.get("message_text") or "").strip()
    token = name or (content.split(maxsplit=1)[0].lstrip("/#") if content else "")
    if token in {"订阅重置", "gemini订阅重置", "gemini订阅"}:
        return "subscribe"
    if token in {"取消订阅重置", "取消重置订阅", "gemini取消订阅重置", "gemini取消订阅"}:
        return "unsubscribe"
    return "query"


def _is_subscribed(db: Session, binding: BotPlugin, conversation_id: int, provider: str = PROVIDER_CODEX) -> bool:
    suffix = ":gemini" if provider == PROVIDER_GEMINI else ""
    row = db.scalar(
        select(PluginStateRecord).where(
            PluginStateRecord.tenant_id == binding.tenant_id,
            PluginStateRecord.bot_plugin_id == binding.id,
            PluginStateRecord.namespace == SUBSCRIPTION_NAMESPACE,
            PluginStateRecord.state_key == f"direct:{int(conversation_id)}{suffix}",
        )
    )
    if not row:
        return False
    payload = _parse_json_object(row.payload_json)
    return bool(payload.get("subscribed")) and _normalize_provider(payload.get("provider")) == provider


def _set_subscription(
    db: Session,
    binding: BotPlugin,
    conversation: Conversation,
    subscribed: bool,
    provider: str = PROVIDER_CODEX,
) -> None:
    key = _subscription_key(conversation, provider)
    row = db.scalar(
        select(PluginStateRecord).where(
            PluginStateRecord.tenant_id == binding.tenant_id,
            PluginStateRecord.bot_plugin_id == binding.id,
            PluginStateRecord.namespace == SUBSCRIPTION_NAMESPACE,
            PluginStateRecord.state_key == key,
        )
    )
    payload = json.dumps(
        {
            "subscribed": subscribed,
            "provider": provider,
            "conversation_id": int(conversation.id),
            "updated_at": now_shanghai().isoformat(),
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    if row is None:
        db.add(
            PluginStateRecord(
                tenant_id=binding.tenant_id,
                bot_plugin_id=binding.id,
                namespace=SUBSCRIPTION_NAMESPACE,
                state_key=key,
                payload_json=payload,
            )
        )
    else:
        row.payload_json = payload
    db.flush()


def _parse_json_object(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    if isinstance(raw, Mapping):
        return dict(raw)
    return {}


def _resolve_target_conversations(
    db: Session,
    binding: BotPlugin,
    *,
    conversation_id: int | None = None,
    provider: str = PROVIDER_CODEX,
) -> list[Conversation]:
    """Groups with the plugin enabled plus direct chats that explicitly subscribed."""
    bot_id = int(binding.bot_id)

    def _allowed(conversation: Conversation) -> bool:
        channel = db.get(Channel, int(conversation.channel_id or 0))
        if channel is None:
            return False
        if str(conversation.chat_type or "").strip().lower() == "direct":
            if not _is_subscribed(db, binding, int(conversation.id), provider):
                return False
        elif str(conversation.chat_type or "").strip().lower() != "group":
            return False
        return plugin_group_conversation_enabled(
            db, channel=channel, conversation=conversation, plugin_code=PLUGIN_CODE
        )

    if conversation_id:
        conversation = db.get(Conversation, int(conversation_id))
        if conversation is None or int(conversation.bot_id) != bot_id:
            return []
        if str(conversation.chat_type or "").strip().lower() not in {"group", "direct"}:
            return []
        channel = db.get(Channel, int(conversation.channel_id or 0))
        if channel is None or not channel.is_enabled:
            return []
        return [conversation] if _allowed(conversation) else []

    group_stmt = (
        select(Conversation)
        .join(Channel, Channel.id == Conversation.channel_id)
        .where(
            Conversation.bot_id == bot_id,
            Conversation.chat_type == "group",
            Channel.is_enabled.is_(True),
        )
        .order_by(Conversation.id.asc())
    )
    result = [item for item in db.scalars(group_stmt).all() if _allowed(item)]

    sub_rows = db.scalars(
        select(PluginStateRecord).where(
            PluginStateRecord.tenant_id == binding.tenant_id,
            PluginStateRecord.bot_plugin_id == binding.id,
            PluginStateRecord.namespace == SUBSCRIPTION_NAMESPACE,
        )
    ).all()
    subscribed_ids = sorted({
        int(_parse_json_object(row.payload_json).get("conversation_id") or 0)
        for row in sub_rows
        if _parse_json_object(row.payload_json).get("subscribed")
        and _normalize_provider(_parse_json_object(row.payload_json).get("provider")) == provider
    } - {0})
    if subscribed_ids:
        direct_stmt = (
            select(Conversation)
            .join(Channel, Channel.id == Conversation.channel_id)
            .where(
                Conversation.id.in_(tuple(subscribed_ids)),
                Conversation.bot_id == bot_id,
                Conversation.chat_type == "direct",
                Channel.is_enabled.is_(True),
            )
            .order_by(Conversation.id.asc())
        )
        result.extend(item for item in db.scalars(direct_stmt).all() if _allowed(item))
    return result


def _conversation_for_subscription(
    db: Session, request: PluginExecutionRequest
) -> tuple[BotPlugin | None, Conversation | None, str]:
    context = request.context
    if context is None or not context.conversation_id:
        return None, None, "个人订阅只能在私聊会话中操作。"
    binding = db.get(BotPlugin, int(context.binding_id))
    if (
        binding is None
        or int(binding.tenant_id) != int(context.tenant_id)
        or int(binding.bot_id) != int(context.bot_id)
    ):
        return None, None, "插件绑定不存在。"
    conversation = db.get(Conversation, int(context.conversation_id))
    if (
        conversation is None
        or int(conversation.tenant_id) != int(context.tenant_id)
        or int(conversation.bot_id) != int(context.bot_id)
    ):
        return None, None, "当前会话不存在。"
    if str(conversation.chat_type or "").strip().lower() != "direct":
        return None, None, "个人订阅请在与机器人的私聊中发送「订阅重置」。"
    return binding, conversation, ""


def subscribe_direct(
    db: Session,
    request: PluginExecutionRequest,
    *,
    include_report: bool = True,
    provider: str = PROVIDER_CODEX,
) -> PluginExecutionResult:
    binding, conversation, error = _conversation_for_subscription(db, request)
    if error or binding is None or conversation is None:
        return PluginExecutionResult(
            ok=True, status="completed", message=error,
            output={"provider_status": "subscription_requires_direct",
                    "reply_text": error,
                    "replies": standard_replies([text_reply(error)])},
        )
    _set_subscription(db, binding, conversation, True, provider)
    if provider == PROVIDER_GEMINI:
        reply = "已开启个人 Gemini 重置速报订阅，后续将在私聊推送重置速报/每日预测。\n发送「取消订阅重置 gemini」可关闭。"
        done_message = "已开启个人 Gemini 重置速报订阅。"
    else:
        reply = "已开启个人 Codex 重置速报订阅，后续将在私聊推送重置速报/每日预测。\n发送「取消订阅重置」可关闭。"
        done_message = "已开启个人 Codex 重置速报订阅。"
    if include_report:
        try:
            reply += "\n\n" + format_command_reply(request.config, db=db, context=request.context, provider=provider)
        except Exception:  # noqa: BLE001 - subscription is already saved
            reply += "\n\n当前预测暂时获取失败，后续轮询会继续推送。"
    return PluginExecutionResult(
        ok=True, status="completed", message=done_message,
        output={"provider_status": "subscribed", "reply_text": reply,
                "replies": standard_replies([text_reply(reply)])},
    )


def unsubscribe_direct(
    db: Session,
    request: PluginExecutionRequest,
    *,
    provider: str = PROVIDER_CODEX,
) -> PluginExecutionResult:
    binding, conversation, error = _conversation_for_subscription(db, request)
    if error or binding is None or conversation is None:
        return PluginExecutionResult(
            ok=True, status="completed", message=error,
            output={"provider_status": "subscription_requires_direct",
                    "reply_text": error,
                    "replies": standard_replies([text_reply(error)])},
        )
    _set_subscription(db, binding, conversation, False, provider)
    reply = "已取消个人 Gemini 重置速报订阅。" if provider == PROVIDER_GEMINI else "已取消个人 Codex 重置速报订阅。"
    return PluginExecutionResult(
        ok=True, status="completed", message=reply,
        output={"provider_status": "unsubscribed", "reply_text": reply,
                "replies": standard_replies([text_reply(reply)])},
    )


def _schedule_override_chatrooms(db: Session, binding: BotPlugin) -> set[int]:
    """Groups that override the schedule switch get their own scheduled job."""
    scopes = db.scalars(
        select(GroupPluginScope).where(
            GroupPluginScope.bot_plugin_id == binding.id,
            GroupPluginScope.tenant_id == binding.tenant_id,
            GroupPluginScope.enabled.is_(True),
            GroupPluginScope.config_override_json.isnot(None),
        )
    ).all()
    result: set[int] = set()
    for scope in scopes:
        override = _parse_json_object(scope.config_override_json)
        if "auto_push_enabled" in override or "gemini_auto_push_enabled" in override:
            result.add(int(scope.chatroom_id))
    return result


def _exclude_override_chatrooms(
    db: Session,
    conversations: list[Conversation],
    chatroom_ids: set[int],
) -> list[Conversation]:
    if not chatroom_ids:
        return conversations
    result: list[Conversation] = []
    for conversation in conversations:
        room_id = db.scalar(
            select(Chatroom.id).where(
                Chatroom.channel_id == conversation.channel_id,
                Chatroom.external_id == conversation.external_id,
            )
        )
        if room_id is not None and int(room_id) in chatroom_ids:
            continue
        result.append(conversation)
    return result


def _load_states(
    db: Session,
    binding: BotPlugin,
    conversations: list[Conversation],
    provider: str = PROVIDER_CODEX,
) -> tuple[dict[int, dict[str, Any]], dict[str, PluginStateRecord]]:
    keys = {_state_key(item, provider): int(item.id) for item in conversations}
    if not keys:
        return {}, {}
    rows = db.scalars(
        select(PluginStateRecord).where(
            PluginStateRecord.tenant_id == binding.tenant_id,
            PluginStateRecord.bot_plugin_id == binding.id,
            PluginStateRecord.namespace == STATE_NAMESPACE,
            PluginStateRecord.state_key.in_(tuple(keys)),
        )
    ).all()
    rows_by_key = {row.state_key: row for row in rows}
    states = {
        conversation_id: _parse_json_object(rows_by_key[key].payload_json)
        for key, conversation_id in keys.items()
        if key in rows_by_key
    }
    return states, rows_by_key


def _save_states(
    db: Session,
    binding: BotPlugin,
    updates: Mapping[int, dict[str, Any]],
    conversations: list[Conversation],
    rows_by_key: dict[str, PluginStateRecord],
    provider: str = PROVIDER_CODEX,
) -> None:
    if not updates:
        return
    keys = {int(item.id): _state_key(item, provider) for item in conversations}
    for conversation_id, state in updates.items():
        key = keys.get(int(conversation_id))
        if not key:
            continue
        payload = json.dumps(state, ensure_ascii=False, sort_keys=True)
        row = rows_by_key.get(key)
        if row is None:
            db.add(
                PluginStateRecord(
                    tenant_id=binding.tenant_id,
                    bot_plugin_id=binding.id,
                    namespace=STATE_NAMESPACE,
                    state_key=key,
                    payload_json=payload,
                )
            )
        else:
            row.payload_json = payload
    db.flush()


def _provider_label(provider: str) -> str:
    return "Gemini" if provider == PROVIDER_GEMINI else "Codex"


def _run_provider_schedule(
    db: Session,
    request: PluginExecutionRequest,
    binding: BotPlugin,
    config: CodexResetConfig,
    provider: str,
    targeted_conversation_id: int | None,
    now,
) -> dict[str, Any]:
    label = _provider_label(provider)
    conversations = _resolve_target_conversations(
        db, binding, conversation_id=targeted_conversation_id, provider=provider
    )
    if not targeted_conversation_id and conversations:
        conversations = _exclude_override_chatrooms(
            db, conversations, _schedule_override_chatrooms(db, binding)
        )
    result: dict[str, Any] = {
        "provider": provider,
        "ok": True,
        "status": "skipped",
        "message": "",
        "target_count": len(conversations),
        "queued_conversation_count": 0,
        "event_conversation_count": 0,
        "outbound_job_ids": [],
        "failed_targets": [],
        "updated_state_count": 0,
    }
    if not conversations:
        result.update({
            "reason": "no_target_conversations",
            "message": f"没有已开启 {label} 重置预测的群聊或私聊订阅。",
        })
        return result

    try:
        snapshot = fetch_gemini_snapshot(config) if provider == PROVIDER_GEMINI else fetch_snapshot(config)
    except Exception as exc:  # noqa: BLE001 - scheduled result must report a stable failure
        result.update({
            "ok": False,
            "status": "error",
            "reason": "fetch_failed",
            "message": f"{label} 重置预测获取失败：{type(exc).__name__}",
            "error": f"{type(exc).__name__}: {exc}",
        })
        return result

    states, rows_by_key = _load_states(db, binding, conversations, provider)
    translation_cache: dict[str, str] = {}

    def translator(text: str) -> str:
        key = str(text or "").strip()
        if not key:
            return ""
        if key not in translation_cache:
            translation_cache[key] = _translate_event(db, request.context, key, config, provider=provider)
        return translation_cache[key]

    messages: dict[int, str] = {}
    state_updates: dict[int, dict[str, Any]] = {}
    for conversation in conversations:
        conversation_id = int(conversation.id)
        previous_state = states.get(conversation_id) or {}
        events, next_state = compute_events(
            snapshot, previous_state, config, now=now, translator=translator,
        )
        if next_state != previous_state:
            state_updates[conversation_id] = next_state
        if events:
            messages[conversation_id] = "\n\n".join(events)

    if not messages:
        _save_states(db, binding, state_updates, conversations, rows_by_key, provider)
        result.update({
            "status": "skipped" if not state_updates else "completed",
            "message": "预测暂无变化。" if not state_updates else "已更新重置预测状态。",
            "updated_state_count": len(state_updates),
        })
        return result

    target_conversations = [item for item in conversations if int(item.id) in messages]
    batch_result = enqueue_outbound_jobs_by_conversation(
        db,
        conversations=target_conversations,
        plugin_code=PLUGIN_CODE,
        related_type="codex_reset_binding" if provider == PROVIDER_CODEX else "gemini_reset_binding",
        related_id=binding.id,
        priority=70,
        payload_builder=lambda conversation, _channel: [
            {
                "external_id": conversation.external_id,
                "receiver_id": conversation.external_id,
                "chat_type": conversation.chat_type,
                "message_type": "text",
                "content": messages[int(conversation.id)],
            }
        ],
        log_context={"binding_id": binding.id, "provider": provider},
    )
    pushed_ids = [int(item) for item in batch_result.get("pushed_conversation_ids") or []]
    final_updates = {
        conversation_id: state
        for conversation_id, state in state_updates.items()
        if conversation_id not in messages or conversation_id in pushed_ids
    }
    _save_states(db, binding, final_updates, conversations, rows_by_key, provider)

    job_ids = list(batch_result.get("job_ids") or [])
    failed_targets = list(batch_result.get("failed_targets") or [])
    queued_count = len(pushed_ids)
    summary = f"已向 {queued_count} 个会话创建 {label} 重置速报推送任务。"
    if failed_targets:
        summary += f" {len(failed_targets)} 个群聊创建失败。"
    result.update({
        "ok": not failed_targets,
        "status": "completed" if not failed_targets else "partial",
        "message": summary,
        "queued_conversation_count": queued_count,
        "event_conversation_count": len(messages),
        "outbound_job_ids": job_ids,
        "failed_targets": failed_targets,
        "updated_state_count": len(final_updates),
    })
    return result


def execute_scheduled_action(db: Session, request: PluginExecutionRequest) -> PluginExecutionResult:
    if request.action != SCHEDULE_ACTION_KEY:
        return PluginExecutionResult(
            ok=False,
            status="unsupported",
            message=f"不支持的 Codex 重置预测动作: {request.action}",
        )
    if request.context is None:
        return PluginExecutionResult(ok=False, status="error", message="Codex 重置预测缺少可信运行上下文。")

    binding = db.get(BotPlugin, int(request.context.binding_id))
    if (
        binding is None
        or int(binding.tenant_id) != int(request.context.tenant_id)
        or int(binding.bot_id) != int(request.context.bot_id)
    ):
        return PluginExecutionResult(ok=False, status="error", message="Codex 重置预测插件绑定不存在。")

    config = load_config(request.config)
    if not config.auto_push_enabled:
        return PluginExecutionResult(
            ok=True,
            status="skipped",
            message="重置预测自动推送已关闭。",
            output={"reason": "disabled"},
        )

    targeted_conversation_id = int(request.context.conversation_id) if request.context.conversation_id else None
    providers = [PROVIDER_CODEX]
    if config.gemini_auto_push_enabled:
        providers.append(PROVIDER_GEMINI)

    now = now_shanghai()
    results = [
        _run_provider_schedule(db, request, binding, config, provider, targeted_conversation_id, now)
        for provider in providers
    ]
    errors = [item for item in results if item["status"] == "error"]
    healthy = [item for item in results if item["status"] != "error"]
    failed_targets = [target for item in results for target in item.get("failed_targets") or []]
    job_ids = [job_id for item in results for job_id in item.get("outbound_job_ids") or []]
    queued_count = sum(int(item.get("queued_conversation_count") or 0) for item in results)
    event_count = sum(int(item.get("event_conversation_count") or 0) for item in results)
    updated_count = sum(int(item.get("updated_state_count") or 0) for item in results)
    output = {
        "target_count": sum(int(item.get("target_count") or 0) for item in results),
        "queued_conversation_count": queued_count,
        "event_conversation_count": event_count,
        "outbound_job_ids": job_ids,
        "failed_targets": failed_targets,
        "updated_state_count": updated_count,
        "provider_results": results,
    }
    if not healthy:
        return PluginExecutionResult(
            ok=False,
            status="error",
            message="；".join(item["message"] for item in errors) or "重置预测获取失败。",
            output=output,
        )
    if queued_count <= 0:
        if updated_count > 0:
            return PluginExecutionResult(ok=True, status="completed", message="已更新重置预测状态。", output=output)
        return PluginExecutionResult(ok=True, status="skipped", message="预测暂无变化。", output=output)

    messages = [item["message"] for item in results if int(item.get("queued_conversation_count") or 0) > 0]
    message = " ".join(messages) or "已创建重置速报推送任务。"
    if failed_targets:
        message += f" {len(failed_targets)} 个群聊创建失败。"
    ok = not failed_targets and not errors
    status = "completed" if ok else "partial"
    return PluginExecutionResult(ok=ok, status=status, message=message, output=output)


def format_command_reply(
    config: Mapping[str, Any] | None,
    *,
    db: Session | None = None,
    context=None,
    provider: str = PROVIDER_CODEX,
) -> str:
    cfg = load_config(config)
    provider = _normalize_provider(provider)
    snapshot = fetch_gemini_snapshot(cfg) if provider == PROVIDER_GEMINI else fetch_snapshot(cfg)
    report = format_forecast_report(snapshot, cfg)
    headline = snapshot.timeline_events[0] if snapshot.timeline_events else None
    if headline:
        translation = (
            _translate_event(db, context, str(headline.get("summary") or ""), cfg, provider=provider)
            if db is not None
            else ""
        )
        if (
            provider == PROVIDER_GEMINI
            and not translation
            and snapshot.latest_reset_translation
            and str(headline.get("id") or "") == snapshot.latest_reset_id
        ):
            translation = snapshot.latest_reset_translation
        report += "\n\n" + _event_report(headline, snapshot, cfg, translation)
    return report


__all__ = [
    "CodexResetConfig",
    "ForecastSnapshot",
    "PLUGIN_CODE",
    "PROVIDER_CODEX",
    "PROVIDER_GEMINI",
    "SCHEDULE_ACTION_KEY",
    "compute_events",
    "execute_scheduled_action",
    "fetch_forecast",
    "fetch_gemini_snapshot",
    "fetch_snapshot",
    "fetch_timeline",
    "format_command_reply",
    "format_forecast_report",
    "format_gemini_report",
    "format_snapshot_text",
    "load_config",
    "resolve_operation",
    "resolve_provider",
    "snapshot_from_gemini_payload",
    "snapshot_from_payload",
    "subscribe_direct",
    "unsubscribe_direct",
]

"""Codex/GPT reset forecast polling and group push helpers.

Data source: https://codex-reset.com/api/forecast (public forecast API).
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping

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
DEFAULT_API_BASE_URL = "https://codex-reset.com"
CONFIDENCE_LABELS = {"low": "低", "medium": "中", "high": "高"}
ALERT_KIND_LABELS = {
    "reset": "重置",
    "banked": "存储重置",
    "banked_reset": "存储重置",
    "signal": "强信号",
    "strong_signal": "强信号",
    "hint": "暗示",
}
ALERT_STATE_LABELS = {
    "confirmed": "已确认",
    "observed": "已观测",
    "pending": "待确认",
    "teased": "已预告",
}
CLOCK_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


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


def _api_base(value: Any) -> str:
    raw = str(value or DEFAULT_API_BASE_URL).strip().rstrip("/")
    match = re.match(r"^https?://[^/\s]+", raw)
    if not match:
        return DEFAULT_API_BASE_URL
    return raw


def load_config(raw: Mapping[str, Any] | None) -> CodexResetConfig:
    data = raw if isinstance(raw, Mapping) else {}
    return CodexResetConfig(
        api_base_url=_api_base(data.get("api_base_url")),
        request_timeout_seconds=_bounded_int(data.get("request_timeout_seconds"), 20, 5, 45),
        auto_push_enabled=_as_bool(data.get("auto_push_enabled"), True),
        poll_interval_seconds=_bounded_int(data.get("poll_interval_seconds"), 300, 120, 3600),
        push_initial_summary=_as_bool(data.get("push_initial_summary"), True),
        notify_events=_as_bool(data.get("notify_events"), True),
        notify_probability=_as_bool(data.get("notify_probability"), True),
        probability_alert_percent=_bounded_int(data.get("probability_alert_percent"), 50, 10, 95),
        probability_cooldown_hours=_bounded_int(data.get("probability_cooldown_hours"), 6, 1, 72),
        daily_summary_enabled=_as_bool(data.get("daily_summary_enabled"), True),
        daily_summary_time=_clock_time(data.get("daily_summary_time"), (9, 0)),
        include_source_link=_as_bool(data.get("include_source_link"), True),
    )


def fetch_forecast(config: CodexResetConfig) -> dict[str, Any]:
    client = PluginHttpClient()
    response = client.request(
        "GET",
        f"{config.api_base_url}/api/forecast",
        headers={"User-Agent": "fulcrum/1.0", "Accept": "application/json"},
        connect_timeout_seconds=min(6, config.request_timeout_seconds),
        total_timeout_seconds=config.request_timeout_seconds,
        max_response_bytes=2 * 1024 * 1024,
        retry_count=1,
    )
    if not 200 <= response.status_code < 300:
        raise ValueError(f"预测接口返回 HTTP {response.status_code}")
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("预测接口响应不是 JSON 对象")
    return payload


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


def snapshot_from_payload(payload: Mapping[str, Any]) -> ForecastSnapshot:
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
    pace = outlook.get("pace") if isinstance(outlook.get("pace"), Mapping) else {}
    pace_copy = ((pace.get("copy") or {}).get("zh") or {}) if isinstance(pace.get("copy"), Mapping) else {}
    if isinstance(pace_copy, Mapping):
        pace_text = str(pace_copy.get("value") or pace_copy.get("chip") or "").strip()
    if not pace_text:
        cadence = payload.get("cadence") if isinstance(payload.get("cadence"), Mapping) else {}
        try:
            median = float(cadence.get("recent_median_days"))
            if median > 0:
                pace_text = f"近期节奏 ≈ 每 {median:g} 天"
        except (TypeError, ValueError):
            pace_text = ""

    age_days: float | None = None
    try:
        if payload.get("age_days") is not None:
            age_days = float(payload.get("age_days"))
    except (TypeError, ValueError):
        age_days = None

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
    )


def _short_time(value: str) -> str:
    text = format_shanghai_time(value) if value else "-"
    if len(text) >= 16 and re.match(r"^\d{4}-\d{2}-\d{2} ", text):
        return text[5:16]
    return text


def _probability_range_text(value: tuple[int, int] | None) -> str:
    if not value:
        return ""
    return f"（区间 {value[0]}%–{value[1]}%）"


def _reset_summary(snap: ForecastSnapshot) -> str:
    if not snap.last_reset_at:
        return ""
    text = f"{_short_time(snap.last_reset_at)}（北京时间）"
    if snap.age_days is not None:
        text += f"，{snap.age_days:.1f} 天前"
    return text


def _alert_line(snap: ForecastSnapshot) -> str:
    if not snap.alert_summary and not snap.alert_id:
        return ""
    parts = []
    kind = ALERT_KIND_LABELS.get(snap.alert_kind, snap.alert_kind)
    state = ALERT_STATE_LABELS.get(snap.alert_state, snap.alert_state)
    labels = " · ".join(item for item in (kind, state) if item)
    body = snap.alert_summary or "新提醒"
    if labels:
        body = f"{labels}：{body}"
    if snap.alert_at:
        body += f"（{_short_time(snap.alert_at)} 北京时间）"
    return body


def format_snapshot_text(
    snap: ForecastSnapshot,
    config: CodexResetConfig,
    *,
    title: str = "Codex 重置预测",
    include_title: bool = True,
) -> str:
    lines: list[str] = []
    if include_title:
        lines.append(title)
    scope_note = "全局或新增存储重置" if snap.probability_scope == "global_or_new_banked" else "全局重置"
    lines.append(f"未来 24 小时：{snap.prob_24h}%{_probability_range_text(snap.range_24h)}")
    lines.append(f"未来 48 小时：{snap.prob_48h}%{_probability_range_text(snap.range_48h)}")
    lines.append(f"口径：{scope_note}")
    reset_text = _reset_summary(snap)
    if reset_text:
        lines.append(f"最近重置：{reset_text}")
    if snap.time_window_label:
        tz = f"（{snap.time_window_timezone}）" if snap.time_window_timezone else ""
        lines.append(f"常见时段：{snap.time_window_label}{tz}")
    if snap.confidence:
        conf = CONFIDENCE_LABELS.get(snap.confidence.lower(), snap.confidence)
        lines.append(f"模型置信度：{conf}")
    if snap.pace_text:
        lines.append(f"近期节奏：{snap.pace_text}")
    alert_text = _alert_line(snap)
    if alert_text:
        lines.append(f"最新提醒：{alert_text}")
    if snap.updated_at:
        lines.append(f"数据更新：{_short_time(snap.updated_at)}（北京时间）")
    if config.include_source_link:
        lines.append("来源：https://codex-reset.com/")
    return "\n".join(lines)


def _at_or_after(now, clock: tuple[int, int]) -> bool:
    return (now.hour, now.minute) >= clock


def compute_events(
    snap: ForecastSnapshot,
    state: Mapping[str, Any] | None,
    config: CodexResetConfig,
    *,
    now=None,
) -> tuple[list[str], dict[str, Any]]:
    """Calculate push messages and next per-group state from a forecast snapshot."""
    current = now or now_shanghai()
    previous = dict(state) if isinstance(state, Mapping) else {}
    initialized = bool(previous.get("initialized"))
    threshold = config.probability_alert_percent
    above = snap.prob_24h >= threshold
    now_ts = current.timestamp()
    today = current.strftime("%Y-%m-%d")

    next_state: dict[str, Any] = {
        "initialized": True,
        "last_alert_id": snap.alert_id,
        "last_alert_state": snap.alert_state,
        "last_reset_at": snap.last_reset_at,
        "prob_above": above,
        "last_prob_alert_at": float(previous.get("last_prob_alert_at") or 0),
        "last_daily_date": str(previous.get("last_daily_date") or ""),
    }
    events: list[str] = []

    if not initialized:
        if config.push_initial_summary:
            events.append(
                "已开启 Codex 重置推送\n" + format_snapshot_text(snap, config, include_title=False)
            )
        if above:
            next_state["last_prob_alert_at"] = now_ts
        if config.daily_summary_enabled and _at_or_after(current, config.daily_summary_time):
            next_state["last_daily_date"] = today
        return events, next_state

    alert_changed = bool(snap.alert_id) and (
        snap.alert_id != str(previous.get("last_alert_id") or "")
        or snap.alert_state != str(previous.get("last_alert_state") or "")
    )
    reset_changed = bool(snap.last_reset_at) and snap.last_reset_at != str(previous.get("last_reset_at") or "")
    if config.notify_events and (alert_changed or reset_changed):
        is_reset = reset_changed or snap.alert_kind == "reset"
        lines = ["✅ Codex 已重置" if is_reset else "⚠️ Codex 重置新信号"]
        if snap.alert_summary:
            lines.append(snap.alert_summary)
        if not is_reset and snap.alert_kind:
            kind = ALERT_KIND_LABELS.get(snap.alert_kind, snap.alert_kind)
            state_label = ALERT_STATE_LABELS.get(snap.alert_state, snap.alert_state)
            lines.append("类型：" + " · ".join(item for item in (kind, state_label) if item))
        if snap.alert_at:
            lines.append(f"时间：{_short_time(snap.alert_at)}（北京时间）")
        elif snap.last_reset_at:
            lines.append(f"时间：{_short_time(snap.last_reset_at)}（北京时间）")
        lines.append(f"最新预测：24 小时 {snap.prob_24h}% · 48 小时 {snap.prob_48h}%")
        link = snap.alert_url or ("https://codex-reset.com/" if config.include_source_link else "")
        if link:
            lines.append(link)
        events.append("\n".join(lines))

    previous_above = bool(previous.get("prob_above"))
    if config.notify_probability and above and not previous_above:
        last_alert_at = float(previous.get("last_prob_alert_at") or 0)
        if now_ts - last_alert_at >= config.probability_cooldown_hours * 3600:
            lines = [
                "⚡ Codex 重置概率预警",
                f"未来 24 小时重置概率升到 {snap.prob_24h}%（阈值 {threshold}%）",
                f"未来 48 小时：{snap.prob_48h}%",
            ]
            reset_text = _reset_summary(snap)
            if reset_text:
                lines.append(f"最近重置：{reset_text}")
            if config.include_source_link:
                lines.append("来源：https://codex-reset.com/")
            events.append("\n".join(lines))
            next_state["last_prob_alert_at"] = now_ts

    if (
        config.daily_summary_enabled
        and _at_or_after(current, config.daily_summary_time)
        and next_state["last_daily_date"] != today
    ):
        events.append("每日 Codex 重置预测\n" + format_snapshot_text(snap, config, include_title=False))
        next_state["last_daily_date"] = today

    return events, next_state


def _state_key(conversation: Conversation) -> str:
    raw = f"{conversation.channel_id}:{conversation.external_id}".encode("utf-8")
    return "group:" + hashlib.sha256(raw).hexdigest()[:32]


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
    bot_id: int,
    *,
    conversation_id: int | None = None,
) -> list[Conversation]:
    statement = (
        select(Conversation)
        .join(Channel, Channel.id == Conversation.channel_id)
        .where(
            Conversation.bot_id == bot_id,
            Conversation.chat_type == "group",
            Channel.is_enabled.is_(True),
        )
        .order_by(Conversation.id.asc())
    )
    if conversation_id:
        statement = statement.where(Conversation.id == conversation_id)
    rows = list(db.scalars(statement).all())
    result: list[Conversation] = []
    for conversation in rows:
        channel = db.get(Channel, int(conversation.channel_id or 0))
        if channel is None:
            continue
        if plugin_group_conversation_enabled(
            db, channel=channel, conversation=conversation, plugin_code=PLUGIN_CODE
        ):
            result.append(conversation)
    return result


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
        if "auto_push_enabled" in _parse_json_object(scope.config_override_json):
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
) -> tuple[dict[int, dict[str, Any]], dict[str, PluginStateRecord]]:
    keys = {_state_key(item): int(item.id) for item in conversations}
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
) -> None:
    if not updates:
        return
    keys = {int(item.id): _state_key(item) for item in conversations}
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


def message_text(config: Mapping[str, Any] | None) -> str:
    cfg = load_config(config)
    snapshot = snapshot_from_payload(fetch_forecast(cfg))
    return format_snapshot_text(snapshot, cfg)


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
            message="Codex 重置预测自动推送已关闭。",
            output={"reason": "disabled"},
        )

    targeted_conversation_id = int(request.context.conversation_id) if request.context.conversation_id else None
    conversations = _resolve_target_conversations(
        db, binding.bot_id, conversation_id=targeted_conversation_id
    )
    if not targeted_conversation_id and conversations:
        conversations = _exclude_override_chatrooms(
            db, conversations, _schedule_override_chatrooms(db, binding)
        )
    if not conversations:
        return PluginExecutionResult(
            ok=True,
            status="skipped",
            message="没有已开启 Codex 重置预测的群聊。",
            output={"reason": "no_target_conversations", "target_count": 0, "queued_conversation_count": 0},
        )

    try:
        snapshot = snapshot_from_payload(fetch_forecast(config))
    except Exception as exc:  # noqa: BLE001 - scheduled result must report a stable failure
        return PluginExecutionResult(
            ok=False,
            status="error",
            message=f"Codex 重置预测获取失败：{type(exc).__name__}",
            output={"reason": "fetch_failed", "target_count": len(conversations)},
        )

    now = now_shanghai()
    states, rows_by_key = _load_states(db, binding, conversations)
    messages: dict[int, str] = {}
    state_updates: dict[int, dict[str, Any]] = {}
    for conversation in conversations:
        conversation_id = int(conversation.id)
        previous_state = states.get(conversation_id) or {}
        events, next_state = compute_events(snapshot, previous_state, config, now=now)
        if next_state != previous_state:
            state_updates[conversation_id] = next_state
        if events:
            messages[conversation_id] = "\n\n".join(events)

    if not messages:
        _save_states(db, binding, state_updates, conversations, rows_by_key)
        return PluginExecutionResult(
            ok=True,
            status="skipped" if not state_updates else "completed",
            message="预测暂无变化。" if not state_updates else "已更新 Codex 重置预测状态。",
            output={
                "target_count": len(conversations),
                "queued_conversation_count": 0,
                "outbound_job_ids": [],
                "updated_state_count": len(state_updates),
            },
        )

    target_conversations = [item for item in conversations if int(item.id) in messages]
    batch_result = enqueue_outbound_jobs_by_conversation(
        db,
        conversations=target_conversations,
        plugin_code=PLUGIN_CODE,
        related_type="codex_reset_binding",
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
        log_context={"binding_id": binding.id},
    )
    pushed_ids = [int(item) for item in batch_result.get("pushed_conversation_ids") or []]
    final_updates = {
        conversation_id: state
        for conversation_id, state in state_updates.items()
        if conversation_id not in messages or conversation_id in pushed_ids
    }
    _save_states(db, binding, final_updates, conversations, rows_by_key)

    job_ids = list(batch_result.get("job_ids") or [])
    failed_targets = list(batch_result.get("failed_targets") or [])
    queued_count = len(pushed_ids)
    summary = f"已向 {queued_count} 个群聊创建 Codex 重置预测推送任务。"
    if failed_targets:
        summary += f" {len(failed_targets)} 个群聊创建失败。"
    return PluginExecutionResult(
        ok=not failed_targets,
        status="completed" if not failed_targets else "partial",
        message=summary,
        output={
            "target_count": len(conversations),
            "queued_conversation_count": queued_count,
            "event_conversation_count": len(messages),
            "outbound_job_ids": job_ids,
            "failed_targets": failed_targets,
        },
    )


def format_command_reply(config: Mapping[str, Any] | None) -> str:
    cfg = load_config(config)
    snapshot = snapshot_from_payload(fetch_forecast(cfg))
    return format_snapshot_text(snapshot, cfg)


__all__ = [
    "CodexResetConfig",
    "ForecastSnapshot",
    "PLUGIN_CODE",
    "SCHEDULE_ACTION_KEY",
    "compute_events",
    "execute_scheduled_action",
    "fetch_forecast",
    "format_command_reply",
    "format_snapshot_text",
    "load_config",
    "message_text",
    "snapshot_from_payload",
]

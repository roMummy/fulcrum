"""SoulBot 核心逻辑：情绪、关系、过滤、复读、CP、贴图与模型回复。"""

from __future__ import annotations

import base64
import hashlib
import json
import random
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from app.core.time import now_shanghai
from app.services.plugin_runtime.contracts import (
    PluginExecutionContext,
    PluginExecutionRequest,
    PluginExecutionResult,
)
from app.services.plugin_runtime.replies import (
    PluginReplyError,
    image_reply,
    standard_replies,
    text_reply,
)
from app.services.plugin_runtime.state_store import PluginStateStore
from app.services.plugin_runtime.text_generation import (
    PluginTextGenerationClient,
    PluginTextGenerationError,
)


MOOD_NAMESPACE = "mood"
GRUDGE_NAMESPACE = "grudge"
SESSION_NAMESPACE = "session"
REPLY_NAMESPACE = "reply"
MOOD_KEY = "state"
GRUDGE_INDEX_KEY = "index"
MAX_GRUDGE_ENTRIES = 120
MAX_RECENT_REPLIES = 40
MAX_RECENT_STICKERS = 8
MAX_ECHO_ITEMS = 15
MAX_SENDER_LOG = 30
ECHO_WINDOW_SECONDS = 60
RECENT_SENDERS_WINDOW_SECONDS = 300
DEFAULT_MOOD = {"happy": 20, "calm": 30, "energetic": 40, "confident": 50}
SHUTUP_KEYWORDS = ["闭嘴", "别说话", "安静", "滚", "别吵", "shut up", "闭上嘴"]
SHUTUP_DURATION_SECONDS = 600
INSULT_WORDS = ["傻逼", "沙比", "煞笔", "操", "草", "滚", "去死", "垃圾", "废物", "贱", "婊", "脑残", "弱智", "SB", "tmd", "他妈", "妈的", "傻叉", "白痴", "蠢", "傻缺"]
PRAISE_WORDS = ["谢谢", "厉害", "牛", "爱你", "喜欢", "可爱", "棒", "辛苦了", "靠谱"]
BORING_WORDS = {"什么", "这个", "那个", "不是", "可以", "没有", "他们", "我们", "你们", "因为", "所以", "但是", "如果", "已经", "知道", "觉得", "时候", "现在", "还是", "一下", "一个", "就是", "怎么", "这样", "那样", "应该", "也是"}

DEFAULT_TIERS = [
    (-100, -70, "死敌", "你对这个人已经彻底厌恶，连一句话都不想多说，能用一个字解决就绝不说两个字。"),
    (-70, -30, "仇敌", "你很烦这个人，语气阴阳怪气，动不动就翻旧账，人身攻击拉满。"),
    (-30, 0, "路人", "中立，标准嘴臭群友，毒舌但不至于人身攻击。"),
    (0, 30, "熟人", "开始收敛，吐槽变调侃，偶尔会正经回一句。"),
    (30, 55, "朋友", "明显收敛，嘴臭大幅减少，会主动分享，被骂也不怎么生气，还会帮忙。"),
    (55, 75, "好友", "很少骂，语气变温柔，会撒娇、起外号、护短、关心对方。"),
    (75, 90, "挚友", "几乎不骂，愿意说真心话、分享脆弱、无条件支持。"),
    (90, 100, "恋人", "完全不骂，会吃醋、肉麻、撒娇、占有欲拉满。"),
]

SHORT_HARD_MAP = {
    "6": "6你妈",
    "666": "666你妈",
    "哈哈": "笑你妈笑",
    "哈哈哈": "笑你妈笑",
    "牛逼": "牛逼个鬼",
    "牛": "牛个鬼",
    "强": "强个鬼",
    "好": "好个鬼",
}


@dataclass(frozen=True)
class SoulConfig:
    enabled: bool
    bot_name: str
    always_reply_to_mention: bool
    keywords: tuple[str, ...]
    master_sender_id: str
    reply_system_prompt: str
    haiku_prompt: str
    max_message_length: int
    cooldown_ms: int
    topic_ttl_ms: int
    recent_reply_suppress_ms: int
    random_reply_chance: float
    sticker_chance: float
    dismiss_with_sticker_chance: float
    enable_mood_system: bool
    enable_grudge_system: bool
    enable_echo: bool
    enable_cp_detect: bool
    enable_random_event: bool
    ignore_prefix: tuple[str, ...]
    group_reply_mode: str
    private_reply_admins_only: bool
    enable_llm_scoring: bool
    max_reply_chars: int
    use_platform_ai: bool
    llm_api_base: str
    llm_api_key: str
    llm_model: str
    llm_api_protocol: str
    llm_timeout_seconds: int
    admin_sender_ids: tuple[str, ...]
    tick_interval_seconds: int


def _as_bool(value: Any, default: bool) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    return max(minimum, min(maximum, result))


def _as_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        result = default
    return max(minimum, min(maximum, result))


def _as_tuple(value: Any) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    text = str(value or "").strip()
    return tuple(item.strip() for item in re.split(r"[\r\n,;，；]+", text) if item.strip())


def load_config(raw: Mapping[str, Any] | None) -> SoulConfig:
    cfg = raw or {}
    return SoulConfig(
        enabled=_as_bool(cfg.get("enabled"), True),
        bot_name=str(cfg.get("bot_name") or "咕咕嘎嘎").strip()[:40] or "咕咕嘎嘎",
        always_reply_to_mention=_as_bool(cfg.get("always_reply_to_mention"), True),
        keywords=_as_tuple(cfg.get("keywords")) or ("?", "？", "！", "!", "AI", "机器人", "在吗"),
        master_sender_id=str(cfg.get("master_sender_id") or "").strip(),
        reply_system_prompt=str(cfg.get("reply_system_prompt") or "").strip()
        or "你是一个活跃在群聊里的机器人，回复简短口语化，不超过80字，脏话适度，有血有肉，像真实的嘴臭但重感情的人类群友。",
        haiku_prompt=str(cfg.get("haiku_prompt") or "").strip()
        or "判断这条消息机器人要不要回。只回答 YES 或 NO。消息：{message}",
        max_message_length=_as_int(cfg.get("max_message_length"), 500, 50, 4000),
        cooldown_ms=_as_int(cfg.get("cooldown_ms"), 5000, 0, 3_600_000),
        topic_ttl_ms=_as_int(cfg.get("topic_ttl_ms"), 300000, 1000, 86_400_000),
        recent_reply_suppress_ms=_as_int(cfg.get("recent_reply_suppress_ms"), 15000, 0, 3_600_000),
        random_reply_chance=_as_float(cfg.get("random_reply_chance"), 0.15, 0.0, 1.0),
        sticker_chance=_as_float(cfg.get("sticker_chance"), 0.35, 0.0, 1.0),
        dismiss_with_sticker_chance=_as_float(cfg.get("dismiss_with_sticker_chance"), 0.25, 0.0, 1.0),
        enable_mood_system=_as_bool(cfg.get("enable_mood_system"), True),
        enable_grudge_system=_as_bool(cfg.get("enable_grudge_system"), True),
        enable_echo=_as_bool(cfg.get("enable_echo"), True),
        enable_cp_detect=_as_bool(cfg.get("enable_cp_detect"), True),
        enable_random_event=_as_bool(cfg.get("enable_random_event"), False),
        ignore_prefix=_as_tuple(cfg.get("ignore_prefix")) or ("/",),
        group_reply_mode=str(cfg.get("group_reply_mode") or "all").strip().lower(),
        private_reply_admins_only=_as_bool(cfg.get("private_reply_admins_only"), True),
        enable_llm_scoring=_as_bool(cfg.get("enable_llm_scoring"), False),
        max_reply_chars=_as_int(cfg.get("max_reply_chars"), 300, 20, 1000),
        use_platform_ai=_as_bool(cfg.get("use_platform_ai"), True),
        llm_api_base=str(cfg.get("llm_api_base") or "").strip().rstrip("/"),
        llm_api_key=str(cfg.get("llm_api_key") or "").strip(),
        llm_model=str(cfg.get("llm_model") or "").strip(),
        llm_api_protocol=str(cfg.get("llm_api_protocol") or "chat_completions").strip(),
        llm_timeout_seconds=_as_int(cfg.get("llm_timeout_seconds"), 60, 10, 180),
        admin_sender_ids=_as_tuple(cfg.get("admin_sender_ids")),
        tick_interval_seconds=_as_int(cfg.get("tick_interval_seconds"), 300, 60, 3600),
    )


def is_admin(config: SoulConfig, sender_id: str | None) -> bool:
    normalized = str(sender_id or "").strip()
    if not normalized:
        return False
    return normalized in config.admin_sender_ids or (bool(config.master_sender_id) and normalized == config.master_sender_id)


def _ms(now: datetime | None = None) -> int:
    return int((now or now_shanghai()).timestamp() * 1000)


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _clamp(value: int, low: int = -100, high: int = 100) -> int:
    return max(low, min(high, value))


def default_mood(now: datetime | None = None) -> dict[str, Any]:
    return {**DEFAULT_MOOD, "last_updated": _ms(now)}


def load_mood(store: PluginStateStore) -> dict[str, Any]:
    data = store.get(MOOD_NAMESPACE, MOOD_KEY) or {}
    mood = default_mood()
    for key in DEFAULT_MOOD:
        try:
            mood[key] = int(data.get(key, mood[key]))
        except (TypeError, ValueError):
            pass
    mood["last_updated"] = int(data.get("last_updated") or mood["last_updated"])
    return mood


def save_mood(store: PluginStateStore, mood: Mapping[str, Any]) -> None:
    store.put(
        MOOD_NAMESPACE,
        MOOD_KEY,
        {key: int(mood.get(key, 0)) for key in DEFAULT_MOOD}
        | {"last_updated": int(mood.get("last_updated") or _ms())},
        ttl_seconds=365 * 24 * 3600,
    )


def apply_mood_decay(mood: Mapping[str, Any], now: datetime | None = None) -> dict[str, Any]:
    current = now_shanghai() if now is None else now
    now_ms = _ms(current)
    last = int(mood.get("last_updated") or now_ms)
    hours = max(0.0, (now_ms - last) / 3_600_000)
    result = {key: int(mood.get(key, DEFAULT_MOOD[key])) for key in DEFAULT_MOOD}
    if hours < 0.02:
        result["last_updated"] = now_ms
        return result
    decay = hours * 30
    hour = current.hour
    if hour >= 22 or hour < 6:
        target_energy = -10
    elif 9 <= hour < 12:
        target_energy = 60
    elif 14 <= hour < 17:
        target_energy = 45
    elif 19 <= hour < 22:
        target_energy = 30
    else:
        target_energy = 40

    def drift(value: float, target: float) -> int:
        delta = target - value
        return int(value + (1 if delta > 0 else -1) * min(abs(delta), decay))

    result["happy"] = drift(result["happy"], 20)
    result["calm"] = drift(result["calm"], 30)
    result["energetic"] = drift(result["energetic"], target_energy)
    result["confident"] = drift(result["confident"], 50)
    result["last_updated"] = now_ms
    return result


def update_mood(store: PluginStateStore, delta: Mapping[str, float]) -> None:
    mood = apply_mood_decay(load_mood(store))

    def amplify(current: float, change: float) -> float:
        if change == 0:
            return 0
        same = (current < 0 and change < 0) or (current > 60 and change > 0)
        return change * 1.5 if same else change

    for key in DEFAULT_MOOD:
        if key in delta and delta[key] is not None:
            mood[key] = _clamp(int(round(mood[key] + amplify(mood[key], float(delta[key])))))
    mood["last_updated"] = _ms()
    save_mood(store, mood)


def mood_hint(mood: Mapping[str, Any]) -> str:
    h, c, e, cf = (int(mood.get(key, DEFAULT_MOOD[key])) for key in ("happy", "calm", "energetic", "confident"))
    parts: list[str] = []
    if h < -60:
        parts.append("你现在心情极差，很难过/很不爽，说话带刺、懒得宽慰人")
    elif h < -20:
        parts.append("你有点不开心，语气偏丧")
    elif h > 60:
        parts.append("你心情很好，语气轻快，愿意多说两句")
    if c < -60:
        parts.append("你现在很愤怒，脏话密度高，容易爆粗")
    elif c < -20:
        parts.append("你有点烦躁，语气冲")
    elif c > 60:
        parts.append("你很平静，说话克制")
    if e < -40:
        parts.append("你很疲惫，没精力长篇大论，回复要简短甚至只蹦几个字")
    elif e > 60:
        parts.append("你很精神，话多、主动")
    if cf < -50:
        parts.append("你很不自信、脆弱，可能会说出心里软弱的话")
    elif cf > 70:
        parts.append("你很自信，甚至有点傲")
    if not parts:
        return ""
    return "\n\n[当前心情] " + "；".join(parts) + f"（happy={h} calm={c} energetic={e} confident={cf}）。语气要符合以上心情，不要违和。"


def date_hint(now: datetime | None = None) -> str:
    current = now_shanghai() if now is None else now
    hints: list[str] = []
    md = f"{current.month:02d}-{current.day:02d}"
    festivals = {"01-01": "元旦", "02-14": "情人节", "05-20": "520", "06-01": "儿童节", "07-07": "七夕", "10-01": "国庆", "12-25": "圣诞"}
    if md in festivals:
        hints.append(f"今天是{festivals[md]}，可以顺带提一句节日氛围")
    weekday = current.weekday()
    if weekday == 0:
        hints.append("周一，氛围偏丧、打不起精神")
    elif weekday == 4:
        hints.append("周五，氛围兴奋，期待周末")
    elif weekday >= 5:
        hints.append("周末，氛围摆烂、轻松")
    if current.hour >= 23 or current.hour < 6:
        hints.append("深夜，困倦，语气可以带点犯困/emo")
    return ("\n\n[时间氛围] " + "；".join(hints) + "。可自然带入一句，不要生硬。") if hints else ""


def tier_for(score: int) -> tuple[str, str]:
    value = _clamp(int(score))
    for low, high, name, desc in DEFAULT_TIERS:
        if low <= value <= high:
            return name, desc
    return DEFAULT_TIERS[0][2], DEFAULT_TIERS[0][3]


def grudge_key(sender_id: str) -> str:
    return "sender-" + _sha(sender_id)


def load_grudge(store: PluginStateStore, sender_id: str) -> dict[str, Any]:
    data = store.get(GRUDGE_NAMESPACE, grudge_key(sender_id)) or {}
    entry = {
        "sender_id": sender_id,
        "name": str(data.get("name") or ""),
        "friendliness": int(data.get("friendliness") or 0),
        "summary": str(data.get("summary") or ""),
        "chat_counts": dict(data.get("chat_counts") or {}),
        "last_hostile_ts": int(data.get("last_hostile_ts") or 0),
        "word_freq": dict(data.get("word_freq") or {}),
    }
    return entry


def save_grudge(store: PluginStateStore, entry: Mapping[str, Any]) -> None:
    sender_id = str(entry.get("sender_id") or "").strip()
    if not sender_id:
        return
    payload = {
        "sender_id": sender_id,
        "name": str(entry.get("name") or "")[:30],
        "friendliness": _clamp(int(entry.get("friendliness") or 0)),
        "summary": str(entry.get("summary") or "")[:200],
        "chat_counts": {str(k): int(v) for k, v in (entry.get("chat_counts") or {}).items() if str(k)},
        "last_hostile_ts": int(entry.get("last_hostile_ts") or 0),
        "word_freq": {
            str(k): int(v)
            for k, v in sorted(
                (entry.get("word_freq") or {}).items(),
                key=lambda item: int(item[1]),
                reverse=True,
            )[:30]
            if str(k)
        },
    }
    store.put(GRUDGE_NAMESPACE, grudge_key(sender_id), payload, ttl_seconds=365 * 24 * 3600)
    index = store.get(GRUDGE_NAMESPACE, GRUDGE_INDEX_KEY) or {}
    ids = [str(item) for item in index.get("sender_ids") or [] if str(item).strip()]
    if sender_id not in ids:
        ids.append(sender_id)
        ids = ids[-MAX_GRUDGE_ENTRIES:]
        store.put(GRUDGE_NAMESPACE, GRUDGE_INDEX_KEY, {"sender_ids": ids}, ttl_seconds=365 * 24 * 3600)


def list_grudge(store: PluginStateStore) -> list[dict[str, Any]]:
    index = store.get(GRUDGE_NAMESPACE, GRUDGE_INDEX_KEY) or {}
    entries = []
    for sender_id in index.get("sender_ids") or []:
        entry = load_grudge(store, str(sender_id))
        if entry.get("friendliness") or entry.get("summary") or entry.get("name"):
            entries.append(entry)
    entries.sort(key=lambda item: int(item.get("friendliness") or 0), reverse=True)
    return entries


def grudge_hint(store: PluginStateStore, sender_id: str, config: SoulConfig) -> str:
    if not config.enable_grudge_system:
        return ""
    entry = load_grudge(store, sender_id)
    score = int(entry.get("friendliness") or 0)
    tier, desc = tier_for(score)
    hint = f"\n\n[关系档案] 此人好感度 {score}（阶段：{tier}）。{desc}"
    if entry.get("summary"):
        hint += f" 黑历史/印象：{entry['summary']}。"
    hint += " 回复必须符合当前关系阶段的嘴臭程度与亲疏。"
    return hint


def mimic_hint(store: PluginStateStore, sender_id: str) -> str:
    entry = load_grudge(store, sender_id)
    if int(entry.get("friendliness") or 0) < 30:
        return ""
    words = [(str(k), int(v)) for k, v in (entry.get("word_freq") or {}).items() if int(v) >= 3]
    words.sort(key=lambda item: item[1], reverse=True)
    top = [word for word, _ in words[:3]]
    if not top or random.random() > 0.18:
        return ""
    return f"\n\n[学舌] 你跟他混久了，不自觉染上了他的口头禅：\"{'、'.join(top)}\" ，你可以在回复里自然地用上一两个（不要全用），或者吐槽\"都被你带跑了\"。"


def update_grudge(
    store: PluginStateStore,
    sender_id: str,
    sender_name: str,
    user_msg: str,
    chat_id: str,
    score: int,
    summary: str,
    config: SoulConfig,
) -> None:
    if not config.enable_grudge_system or not sender_id:
        return
    entry = load_grudge(store, sender_id)
    if sender_name and not entry.get("name"):
        entry["name"] = sender_name[:30]
    previous = int(entry.get("friendliness") or 0)
    if score > 0 and previous > 0:
        tier, _ = tier_for(previous)
        boost = {"熟人": 1.2, "朋友": 1.5, "好友": 2.0, "挚友": 2.2, "恋人": 2.5}.get(tier, 1.3)
        score = int(round(score * boost))
    entry["friendliness"] = _clamp(previous + score)
    if summary and summary != "无":
        entry["summary"] = summary[:200]
    if score < 0:
        counts = dict(entry.get("chat_counts") or {})
        counts[chat_id] = int(counts.get(chat_id) or 0) + 1
        entry["chat_counts"] = counts
        entry["last_hostile_ts"] = _ms()
    if user_msg and len(user_msg) >= 2:
        words = re.findall(r"[\u4e00-\u9fff]{2,6}", user_msg)
        freq = dict(entry.get("word_freq") or {})
        for word in words:
            if word in BORING_WORDS:
                continue
            freq[word] = int(freq.get(word) or 0) + 1
        entry["word_freq"] = dict(sorted(freq.items(), key=lambda item: item[1], reverse=True)[:30])
    save_grudge(store, entry)


def _session_key(context: PluginExecutionContext) -> str:
    return f"conv:{int(context.conversation_id or 0)}"


def load_session(store: PluginStateStore, context: PluginExecutionContext) -> dict[str, Any]:
    data = store.get(SESSION_NAMESPACE, _session_key(context)) or {}
    return {
        "last_reply_at": int(data.get("last_reply_at") or 0),
        "last_reply_sender": str(data.get("last_reply_sender") or ""),
        "muted_until": int(data.get("muted_until") or 0),
        "disabled": bool(data.get("disabled")),
        "topic": dict(data.get("topic") or {}),
        "recent_senders": list(data.get("recent_senders") or [])[-MAX_SENDER_LOG:],
        "echo": list(data.get("echo") or [])[-MAX_ECHO_ITEMS:],
        "recent_stickers": list(data.get("recent_stickers") or [])[-MAX_RECENT_STICKERS:],
    }


def save_session(store: PluginStateStore, context: PluginExecutionContext, session: Mapping[str, Any]) -> None:
    payload = {
        "last_reply_at": int(session.get("last_reply_at") or 0),
        "last_reply_sender": str(session.get("last_reply_sender") or ""),
        "muted_until": int(session.get("muted_until") or 0),
        "disabled": bool(session.get("disabled")),
        "topic": dict(session.get("topic") or {}),
        "recent_senders": list(session.get("recent_senders") or [])[-MAX_SENDER_LOG:],
        "echo": list(session.get("echo") or [])[-MAX_ECHO_ITEMS:],
        "recent_stickers": list(session.get("recent_stickers") or [])[-MAX_RECENT_STICKERS:],
    }
    store.put(SESSION_NAMESPACE, _session_key(context), payload, ttl_seconds=30 * 24 * 3600)


def record_sender(session: dict[str, Any], sender_id: str, now_ms: int) -> None:
    recent = [item for item in session.get("recent_senders") or [] if now_ms - int(item.get("ts") or 0) <= RECENT_SENDERS_WINDOW_SECONDS * 1000]
    recent.append({"sender_id": sender_id, "ts": now_ms})
    session["recent_senders"] = recent[-MAX_SENDER_LOG:]


def detect_cp(session: Mapping[str, Any]) -> dict[str, Any] | None:
    recent = [item.get("sender_id") for item in session.get("recent_senders") or [] if item.get("sender_id")]
    if len(recent) < 8:
        return None
    counts: dict[tuple[str, str], int] = {}
    for left, right in zip(recent, recent[1:]):
        if left == right:
            continue
        pair = tuple(sorted((str(left), str(right))))
        counts[pair] = counts.get(pair, 0) + 1
    if not counts:
        return None
    pair, count = max(counts.items(), key=lambda item: item[1])
    if count >= 4:
        return {"a": pair[0], "b": pair[1], "count": count}
    return None


def record_echo(session: dict[str, Any], sender_id: str, text: str, now_ms: int) -> str | None:
    normalized = re.sub(r"\s+", "", str(text or ""))[:60]
    if not normalized:
        return None
    items = [item for item in session.get("echo") or [] if now_ms - int(item.get("ts") or 0) <= ECHO_WINDOW_SECONDS * 1000]
    items.append({"sender_id": sender_id, "text": normalized, "ts": now_ms})
    session["echo"] = items[-MAX_ECHO_ITEMS:]
    senders = {item.get("sender_id") for item in session["echo"] if item.get("text") == normalized}
    return normalized if len(senders) >= 3 else None


def echo_reply(text: str) -> str:
    original = str(text or "").strip()
    if original in SHORT_HARD_MAP:
        return SHORT_HARD_MAP[original]
    return random.choice([f"{original}？", f"{original}个鬼", f"你们复读机是吧，{original}", f"{original}...笑死"])


def heuristic_score(user_msg: str, bot_reply: str) -> tuple[int, str]:
    text = str(user_msg or "")
    score = 0
    for word in INSULT_WORDS:
        if word in text:
            score -= 2
    for word in PRAISE_WORDS:
        if word in text:
            score += 2
    if "?" in text or "？" in text:
        score += 1
    if len(text) > 80:
        score += 1
    score = max(-10, min(10, score))
    summary = text.strip()[:40] if score != 0 else ""
    return score, summary


def build_llm_client(db: Any, config: SoulConfig) -> PluginTextGenerationClient:
    if config.use_platform_ai:
        from app.services import ai_dispatch

        setting = ai_dispatch.get_ai_setting(db)
        if setting is not None and getattr(setting, "enabled", False):
            snapshot = ai_dispatch.snapshot_setting(setting)
            if snapshot is not None:
                return PluginTextGenerationClient(
                    api_base=snapshot.api_base,
                    model=snapshot.model,
                    api_key=snapshot.api_key,
                )
    if config.llm_api_base and config.llm_model:
        return PluginTextGenerationClient(
            api_base=config.llm_api_base,
            model=config.llm_model,
            api_key=config.llm_api_key,
        )
    raise PluginTextGenerationError("未配置可用的模型服务")


def generate_text(
    client: PluginTextGenerationClient,
    config: SoulConfig,
    *,
    user_prompt: str,
    system_prompt: str,
    max_tokens: int,
    temperature: float,
    timeout_seconds: int | None = None,
) -> str:
    result = client.generate(
        user_prompt=user_prompt,
        system_prompt=system_prompt,
        user_id="soulbot",
        timeout_seconds=timeout_seconds or config.llm_timeout_seconds,
        temperature=temperature,
        max_tokens=max_tokens,
        api_protocol=config.llm_api_protocol,
    )
    return str(result.text or "").strip()


def judge_should_reply(client: PluginTextGenerationClient, config: SoulConfig, text: str) -> bool:
    prompt = config.haiku_prompt.replace("{message}", text[: config.max_message_length])
    try:
        raw = generate_text(
            client,
            config,
            user_prompt=prompt,
            system_prompt="",
            max_tokens=8,
            temperature=0.0,
            timeout_seconds=25,
        )
    except PluginTextGenerationError:
        return any(keyword.lower() in text.lower() for keyword in config.keywords)
    answer = raw.strip().upper()
    if "YES" in answer and "NO" not in answer:
        return True
    if "NO" in answer and "YES" not in answer:
        return False
    return answer.startswith(("Y", "YES"))


def score_interaction(
    client: PluginTextGenerationClient,
    config: SoulConfig,
    user_msg: str,
    bot_reply: str,
) -> tuple[int, str]:
    if not config.enable_llm_scoring:
        return heuristic_score(user_msg, bot_reply)
    prompt = (
        f"给这段对话打分：用户说\"{user_msg[:120]}\"，机器人回\"{bot_reply[:120]}\"。"
        "请从机器人视角评价用户对你的态度，-10 极度敌意，+10 极度友好，0 中立。"
        "并用 10 字内总结用户给你的印象。只返回 JSON {\"score\": 数字, \"summary\": \"...\"}"
    )
    try:
        raw = generate_text(
            client,
            config,
            user_prompt=prompt,
            system_prompt="你是一个对话评分器，只输出JSON",
            max_tokens=64,
            temperature=0.0,
            timeout_seconds=25,
        )
        matched = re.search(r"\{.*\}", raw, re.S)
        if matched:
            data = json.loads(matched.group(0))
            score = max(-10, min(10, int(data.get("score", 0))))
            return score, str(data.get("summary") or "")[:60]
    except (PluginTextGenerationError, ValueError, TypeError):
        pass
    return heuristic_score(user_msg, bot_reply)


def _load_soul_text() -> str:
    path = Path(__file__).resolve().with_name("SOUL.md")
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        text = ""
    return text[:4000]


def build_reply_prompt(
    store: PluginStateStore,
    config: SoulConfig,
    *,
    sender_id: str,
    sender_name: str,
    text: str,
    is_mentioned: bool,
    is_master: bool,
    cp_pair: Mapping[str, Any] | None,
    topic: Mapping[str, Any] | None,
) -> tuple[str, str]:
    soul = _load_soul_text()
    base_system = config.reply_system_prompt
    if soul:
        base_system = soul + "\n\n" + base_system
    hints = [
        f"\n\n[身份：你的名字叫{config.bot_name}。任何@你的消息都是在直接叫你，必须当作被点名来回应，禁止说不认识自己。]",
        mood_hint(apply_mood_decay(load_mood(store))) if config.enable_mood_system else "",
        date_hint(),
        grudge_hint(store, sender_id, config),
        mimic_hint(store, sender_id),
    ]
    if cp_pair:
        entry = load_grudge(store, sender_id)
        other = str(cp_pair.get("b") if sender_id == cp_pair.get("a") else cp_pair.get("a") or "")
        other_name = str(load_grudge(store, other).get("name") or other[-4:])
        if sender_id in {cp_pair.get("a"), cp_pair.get("b")}:
            if int(entry.get("friendliness") or 0) >= 56:
                hints.append(f"\n\n[CP感知：{other_name}和他最近聊得特别嗨（来回了{cp_pair.get('count')}轮），你有点不高兴/吃醋。可以酸两句。]")
            elif random.random() < 0.3:
                hints.append(f"\n\n[CP感知：他最近跟{other_name}聊得挺密（来回了{cp_pair.get('count')}轮），可以随口调侃一句。]")
        elif random.random() < 0.2:
            hints.append(f"\n\n[CP感知：群里两个人聊得正嗨（来回{cp_pair.get('count')}轮了），你可以吐槽一句。]")
    if is_master:
        hints.append("\n\n[主人提示：这条消息来自你的主人，好感度 100，可以怼但语气更亲近。]")
    if is_mentioned:
        hints.append("\n\n[被@提醒：用户在直接跟你说话，必须以被点名的口吻回应，不要装没看见。]")
    if topic and topic.get("last_user") and topic.get("last_bot"):
        hints.append(f"\n\n[上轮对话] 用户：{str(topic.get('last_user'))[:100]} | 你：{str(topic.get('last_bot'))[:100]}")
    entry = load_grudge(store, sender_id)
    if random.random() < 0.12 and entry.get("summary"):
        summary = str(entry.get("summary"))
        if int(entry.get("friendliness") or 0) < -30:
            hints.append(f"\n\n[记忆回闪：你突然想起跟他的过节：{summary}，可以阴阳一句。]")
        elif int(entry.get("friendliness") or 0) > 30:
            hints.append(f"\n\n[记忆回闪：你想起跟他的温暖回忆：{summary}，可以带一句。]")
        else:
            hints.append(f"\n\n[记忆回闪：你记得他之前：{summary}，可以随意带一嘴。]")
    system_prompt = base_system + "".join(hint for hint in hints if hint)
    display = sender_name or sender_id or "群友"
    user_prompt = f"[群聊] {display}：{text[: config.max_message_length]}"
    if is_mentioned and "[@你]" not in user_prompt:
        user_prompt = "[@你] " + user_prompt
    return system_prompt, user_prompt


def clean_reply(text: str, max_chars: int) -> str:
    value = str(text or "").strip()
    if value.startswith("```"):
        value = re.sub(r"^```(?:json|text)?\s*", "", value, flags=re.I)
        value = re.sub(r"\s*```$", "", value)
    value = re.sub(r"\[\[?\d+\]?\]\([^)]*\)", "", value)
    value = re.sub(r"<ref>[^<]*</ref>", "", value)
    value = re.sub(r"https?://\S+", "", value)
    value = re.sub(r"[ \t]{2,}", " ", value).strip()
    if len(value) > max_chars:
        value = value[:max_chars].rstrip() + "…"
    return value


STICKER_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
_STICKER_CACHE: list[dict[str, Any]] | None = None


def load_stickers() -> list[dict[str, Any]]:
    global _STICKER_CACHE
    if _STICKER_CACHE is not None:
        return _STICKER_CACHE
    root = Path(__file__).resolve().with_name("stickers")
    metadata: dict[str, dict[str, Any]] = {}
    for candidate in (root / "stickers.json", Path(__file__).resolve().with_name("stickers.json")):
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for item in raw:
                    if isinstance(item, Mapping) and item.get("file"):
                        metadata[str(item["file"])] = dict(item)
        except (OSError, ValueError):
            continue
    stickers: list[dict[str, Any]] = []
    if root.is_dir():
        for path in sorted(root.iterdir()):
            if not path.is_file() or path.suffix.lower() not in STICKER_EXTENSIONS:
                continue
            meta = metadata.get(path.name, {})
            stickers.append({
                "file": path.name,
                "path": path,
                "tags": [str(tag) for tag in meta.get("tags") or []],
                "desc": str(meta.get("desc") or ""),
            })
    _STICKER_CACHE = stickers
    return stickers


def pick_sticker(text: str, recent: list[str]) -> dict[str, Any] | None:
    stickers = load_stickers()
    if not stickers:
        return None
    lower = str(text or "").lower()
    scored: list[tuple[dict[str, Any], int]] = []
    for sticker in stickers:
        score = 0
        for tag in sticker.get("tags") or []:
            if tag and tag.lower() in lower:
                score += 2
        scored.append((sticker, score))
    scored.sort(key=lambda item: item[1], reverse=True)
    pool = scored[:20] if len(scored) > 20 else scored
    weighted: list[dict[str, Any]] = []
    for sticker, score in pool:
        if sticker["file"] in recent:
            continue
        weight = score + 2 if score > 0 else 1
        weighted.extend([sticker] * weight)
    if not weighted:
        candidates = [sticker for sticker in stickers if sticker["file"] not in recent]
        if not candidates:
            candidates = stickers
        return random.choice(candidates)
    return random.choice(weighted)


def sticker_reply(sticker: Mapping[str, Any]) -> dict[str, str] | None:
    path = sticker.get("path")
    if not isinstance(path, Path) or not path.is_file():
        return None
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if not data or len(data) > 8 * 1024 * 1024:
        return None
    try:
        return image_reply(base64_data=base64.b64encode(data).decode("ascii"))
    except PluginReplyError:
        return None


def make_result(
    *,
    ok: bool,
    status: str,
    message: str,
    replies: list[Mapping[str, Any]] | None = None,
    consumed: bool = False,
) -> PluginExecutionResult:
    output: dict[str, Any] = {}
    if replies:
        try:
            output["replies"] = standard_replies(list(replies), max_count=3)
        except PluginReplyError:
            output["replies"] = []
    if consumed:
        output["consume"] = True
    return PluginExecutionResult(ok=ok, status=status, message=message, output=output)


def command_admin_required() -> PluginExecutionResult:
    return make_result(ok=True, status="forbidden", message="无权限", replies=[text_reply("仅主人/管理员可以执行这个操作。")])


def command_help(config: SoulConfig) -> PluginExecutionResult:
    text = (
        f"🛠 {config.bot_name} 指令\n\n"
        "📊 状态\n"
        "  心情 / 心情数值 → 查看当前情绪\n"
        "  人际关系 / 查 XX → 查看关系档案\n\n"
        "🎭 操作\n"
        "  贴图 [关键词] → 随机/关键词贴图\n"
        "  重置心情 → 重置情绪（管理员）\n"
        "  开启聊天 / 关闭聊天 / 聊天状态 → 群聊开关（管理员）"
    )
    return make_result(ok=True, status="completed", message="帮助", replies=[text_reply(text)], consumed=True)

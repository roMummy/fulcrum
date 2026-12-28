"""SoulBot 灵魂人格插件入口：群聊观察、智能回复与管理员命令。"""

from __future__ import annotations

import importlib.util
import random
import re
import sys
from pathlib import Path
from typing import Any, Mapping

from app.services.plugin_runtime.contracts import (
    PluginExecutionContext,
    PluginExecutionRequest,
    PluginExecutionResult,
)
from app.services.plugin_runtime.replies import text_reply
from app.services.plugin_runtime.state_store import PluginStateStore
from app.services.plugin_runtime.text_generation import PluginTextGenerationError


def _load_local_module(name: str):
    module_path = Path(__file__).with_name(f"{name}.py")
    module_name = f"{__name__}_{name}"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 SoulBot 模块: {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


service = _load_local_module("service")

MANAGEMENT_COMMANDS = {"开启聊天", "关闭聊天", "聊天状态", "重置心情"}
HELP_COMMANDS = {"帮助", "指令", "help", "菜单"}
COMMANDS = {
    "心情",
    "心情数值",
    "重置心情",
    "人际关系",
    "查",
    "贴图",
    "开启聊天",
    "关闭聊天",
    "聊天状态",
} | HELP_COMMANDS
ROAST_RE = re.compile(r"(?:去骂|帮我骂|给我骂|开骂|开喷|喷|骂|怼)\s*@?([^\s@，,：:。]+)")
URL_RE = re.compile(r"https?://", re.I)


def _text_from_payload(payload: Mapping[str, Any]) -> str:
    for key in ("stripped_message_text", "message_text", "content", "query"):
        value = str(payload.get(key) or "").strip()
        if value:
            return value
    event = payload.get("normalized_event") if isinstance(payload.get("normalized_event"), Mapping) else {}
    message = event.get("message") if isinstance(event.get("message"), Mapping) else {}
    return str(message.get("content") or "").strip()


def _sender_name(payload: Mapping[str, Any], sender_id: str) -> str:
    event = payload.get("normalized_event") if isinstance(payload.get("normalized_event"), Mapping) else {}
    sender = event.get("sender") if isinstance(event.get("sender"), Mapping) else {}
    name = str(sender.get("name") or sender.get("display_name") or "").strip()
    return name or sender_id


def _command(payload: Mapping[str, Any], text: str) -> tuple[str, str]:
    name = str(payload.get("command_name") or "").strip()
    args = str(payload.get("command_args") or "").strip()
    if name and name not in COMMANDS:
        # 剥离前导 / 后的第一个词可能是未知命令，保持无命令处理。
        name = ""
    if not name:
        normalized = text.lstrip("/／").strip()
        first, _, rest = normalized.partition(" ")
        if first in COMMANDS:
            name, args = first, rest.strip()
    return name, args


def _is_mentioned(payload: Mapping[str, Any], context: PluginExecutionContext) -> bool:
    if bool(payload.get("mentioned_self")):
        return True
    event = payload.get("normalized_event") if isinstance(payload.get("normalized_event"), Mapping) else {}
    for key in ("mentioned_self", "at_me", "is_at"):
        if event.get(key):
            return True
    details = event.get("details") if isinstance(event.get("details"), Mapping) else {}
    return bool(details.get("mentioned_self") or details.get("at_me"))


def _sticker_session(session: dict[str, Any]) -> list[str]:
    return [str(item) for item in session.get("recent_stickers") or [] if str(item)]


def _remember_sticker(session: dict[str, Any], file_name: str) -> None:
    recent = _sticker_session(session)
    recent.append(file_name)
    session["recent_stickers"] = recent[-service.MAX_RECENT_STICKERS:]


def _send_sticker(
    store: PluginStateStore,
    session: dict[str, Any],
    *,
    text: str,
) -> Mapping[str, Any] | None:
    sticker = service.pick_sticker(text, _sticker_session(session))
    if not sticker:
        return None
    reply = service.sticker_reply(sticker)
    if reply is None:
        return None
    _remember_sticker(session, str(sticker.get("file") or ""))
    return reply


def _grudge_lines(store: PluginStateStore, limit: int = 15) -> list[str]:
    entries = service.list_grudge(store)
    lines = []
    for entry in entries[:limit]:
        tier, _ = service.tier_for(int(entry.get("friendliness") or 0))
        name = str(entry.get("name") or str(entry.get("sender_id") or "")[-6:])
        summary = str(entry.get("summary") or "")[:20]
        lines.append(f"{name}: {entry.get('friendliness', 0)}（{tier}）{summary}")
    return lines


def _find_grudge(store: PluginStateStore, target: str) -> dict[str, Any] | None:
    wanted = str(target or "").strip()
    if not wanted:
        return None
    for entry in service.list_grudge(store):
        name = str(entry.get("name") or "")
        sender_id = str(entry.get("sender_id") or "")
        summary = str(entry.get("summary") or "")
        if wanted == name or wanted in name or wanted in summary or wanted in sender_id or sender_id.endswith(wanted):
            return entry
    return None


def _mood_text(store: PluginStateStore, detailed: bool) -> str:
    mood = service.apply_mood_decay(service.load_mood(store))
    if detailed:
        return "四维心情：" + " ".join(f"{key}={int(mood[key])}" for key in ("happy", "calm", "energetic", "confident"))
    hint = service.mood_hint(mood).replace("[当前心情] ", "").strip()
    return "当前心情：" + (hint or "平静，没什么波动。")


def _handle_command(
    db: Any,
    request: PluginExecutionRequest,
    context: PluginExecutionContext,
    store: PluginStateStore,
    session: dict[str, Any],
    config: Any,
    command: str,
    args: str,
    text: str,
    is_admin: bool,
) -> PluginExecutionResult | None:
    if command in {"心情", "心情数值"}:
        return service.make_result(
            ok=True,
            status="completed",
            message="心情",
            replies=[text_reply(_mood_text(store, command == "心情数值"))],
            consumed=True,
        )
    if command in HELP_COMMANDS:
        return service.command_help(config)
    if command == "重置心情":
        if not is_admin:
            return service.command_admin_required()
        service.save_mood(store, service.default_mood())
        return service.make_result(ok=True, status="completed", message="已重置", replies=[text_reply("心情已重置为默认值。")], consumed=True)
    if command == "人际关系":
        target = args.strip()
        if target:
            entry = _find_grudge(store, target)
            if entry is None:
                return service.make_result(ok=True, status="not_found", message="未找到", replies=[text_reply(f"未找到「{target}」的档案。")], consumed=True)
            tier, desc = service.tier_for(int(entry.get("friendliness") or 0))
            reply = (
                f"{entry.get('name') or str(entry.get('sender_id'))[-6:]}：好感 {entry.get('friendliness', 0)}（{tier}）\n"
                f"印象：{entry.get('summary') or '无'}\n{desc}"
            )
            return service.make_result(ok=True, status="completed", message="档案", replies=[text_reply(reply)], consumed=True)
        lines = _grudge_lines(store)
        reply = "暂无关系数据。" if not lines else "人际关系 Top15：\n" + "\n".join(lines)
        return service.make_result(ok=True, status="completed", message="关系列表", replies=[text_reply(reply)], consumed=True)
    if command == "查":
        entry = _find_grudge(store, args.strip())
        if entry is None:
            return service.make_result(ok=True, status="not_found", message="未找到", replies=[text_reply(f"未找到「{args.strip()}」的档案。")], consumed=True)
        tier, desc = service.tier_for(int(entry.get("friendliness") or 0))
        reply = (
            f"{entry.get('name') or str(entry.get('sender_id'))[-6:]}：好感 {entry.get('friendliness', 0)}（{tier}）\n"
            f"印象：{entry.get('summary') or '无'}\n{desc}"
        )
        return service.make_result(ok=True, status="completed", message="档案", replies=[text_reply(reply)], consumed=True)
    if command == "贴图":
        sticker = _send_sticker(store, session, text=args or text)
        if sticker is None:
            return service.make_result(ok=True, status="not_found", message="没有贴图", replies=[text_reply("暂时没有可用贴图。")], consumed=True)
        service.save_session(store, context, session)
        return service.make_result(ok=True, status="completed", message="贴图", replies=[sticker], consumed=True)
    if command in MANAGEMENT_COMMANDS:
        if not is_admin:
            return service.command_admin_required()
        if command == "关闭聊天":
            session["disabled"] = True
            service.save_session(store, context, session)
            return service.make_result(ok=True, status="completed", message="已关闭", replies=[text_reply("已关闭本群聊天，发送「开启聊天」可恢复。")], consumed=True)
        if command == "开启聊天":
            session["disabled"] = False
            service.save_session(store, context, session)
            return service.make_result(ok=True, status="completed", message="已开启", replies=[text_reply("已开启本群聊天。")], consumed=True)
        if command == "聊天状态":
            state = "关闭（静默中）" if session.get("disabled") else "开启"
            return service.make_result(ok=True, status="completed", message="状态", replies=[text_reply(f"本群聊天状态：{state}")], consumed=True)
    return None


def _roast_target(text: str, is_mentioned: bool) -> str:
    if not is_mentioned:
        return ""
    matched = ROAST_RE.search(text)
    if not matched:
        return ""
    target = matched.group(1).strip()
    if target.startswith("@"):
        target = target[1:].strip()
    return target[:20]


def _topic_active(session: Mapping[str, Any], sender_id: str, config: Any) -> dict[str, Any] | None:
    topic = session.get("topic") if isinstance(session.get("topic"), Mapping) else None
    if not topic:
        return None
    if str(topic.get("sender_id") or "") != sender_id:
        return None
    updated = int(topic.get("updated_at") or 0)
    if service._ms() - updated > config.topic_ttl_ms:
        return None
    return dict(topic)


def execute_action(request: PluginExecutionRequest) -> PluginExecutionResult:
    if request.action == "reload":
        config = service.load_config(request.config)
        return PluginExecutionResult(
            ok=True,
            status="running",
            message="SoulBot 已就绪。",
            output={
                "bot_name": config.bot_name,
                "commands": sorted(COMMANDS),
                "stickers": len(service.load_stickers()),
            },
        )
    return PluginExecutionResult(ok=False, status="unsupported", message="不支持此操作")


def matches_event(context) -> dict[str, object]:
    config = service.load_config(getattr(context, "binding_config", {}) or {})
    if not config.enabled:
        return {"matched": False, "reason": "soulbot_disabled"}
    chat_type = str(getattr(context, "chat_type", "") or "").strip().lower()
    message_type = str(getattr(context, "message_type", "") or "").strip().lower()
    if chat_type not in {"group", "direct"} or message_type not in {"text", "quote"}:
        return {"matched": False, "reason": "soulbot_unsupported_message"}
    command_name = str(getattr(context, "command_name", "") or "").strip()
    sender_id = str(getattr(context, "sender_id", "") or "").strip()
    if chat_type == "direct" and config.private_reply_admins_only and not service.is_admin(config, sender_id):
        return {"matched": False, "reason": "soulbot_private_admin_only"}
    if chat_type == "group" and config.group_reply_mode == "off" and command_name not in MANAGEMENT_COMMANDS:
        return {"matched": False, "reason": "soulbot_group_off"}
    return {"matched": True, "reason": "soulbot_message"}


def execute_message_action(db: Any, request: PluginExecutionRequest) -> PluginExecutionResult:
    if request.action != "execute":
        return execute_action(request)
    context = request.context
    if context is None or not context.conversation_id:
        return PluginExecutionResult(ok=False, status="missing_context", message="缺少会话上下文")

    config = service.load_config(request.config)
    if not config.enabled:
        return PluginExecutionResult(ok=True, status="disabled", message="SoulBot 未启用")

    payload = request.payload or {}
    text = _text_from_payload(payload)
    command, args = _command(payload, text)
    sender_id = str(context.sender_id or "").strip()
    sender_name = _sender_name(payload, sender_id)
    is_private = str(context.chat_type or "").strip().lower() == "direct"
    is_mentioned = _is_mentioned(payload, context)
    is_admin = service.is_admin(config, sender_id)
    if is_private and config.private_reply_admins_only and not is_admin:
        return PluginExecutionResult(ok=True, status="ignored", message="私聊仅管理员可用")

    store = PluginStateStore(db, context)
    session = service.load_session(store, context)
    now_ms = service._ms()

    handled = _handle_command(db, request, context, store, session, config, command, args, text, is_admin)
    if handled is not None:
        return handled

    if not text:
        return PluginExecutionResult(ok=True, status="ignored", message="空消息")
    if session.get("disabled") and not is_admin:
        service.save_session(store, context, session)
        return PluginExecutionResult(ok=True, status="ignored", message="本群聊天已关闭")
    if any(prefix and text.startswith(str(prefix)) for prefix in config.ignore_prefix):
        service.save_session(store, context, session)
        return PluginExecutionResult(ok=True, status="ignored", message="忽略前缀")
    if URL_RE.search(text):
        service.save_session(store, context, session)
        return PluginExecutionResult(ok=True, status="ignored", message="忽略链接消息")

    # 闭嘴检测：非 @ 时静音会话，@ 可唤醒。
    if is_mentioned:
        session["muted_until"] = 0
    elif any(keyword in text for keyword in service.SHUTUP_KEYWORDS):
        session["muted_until"] = now_ms + service.SHUTUP_DURATION_SECONDS * 1000
        session["topic"] = {}
        service.save_session(store, context, session)
        return PluginExecutionResult(ok=True, status="ignored", message="已闭嘴")
    if int(session.get("muted_until") or 0) > now_ms and not is_mentioned:
        service.save_session(store, context, session)
        return PluginExecutionResult(ok=True, status="ignored", message="静默中")

    service.record_sender(session, sender_id, now_ms)
    echoed = service.record_echo(session, sender_id, text, now_ms) if config.enable_echo else None
    if echoed and not is_private and random.random() < 0.7:
        replies = [text_reply(service.echo_reply(echoed))]
        sticker = _send_sticker(store, session, text=echoed)
        if sticker:
            replies.append(sticker)
        session["last_reply_at"] = now_ms
        session["last_reply_sender"] = sender_id
        service.save_session(store, context, session)
        return service.make_result(ok=True, status="completed", message="阴阳复读", replies=replies, consumed=True)

    if is_private:
        should_reply = True
    elif is_mentioned and config.always_reply_to_mention:
        should_reply = True
    else:
        topic = _topic_active(session, sender_id, config)
        if topic:
            count = int(topic.get("reply_count") or 1)
            probability = {1: 1.0, 2: 0.85, 3: 0.70, 4: 0.55}.get(count, 0.0)
            if any(word in text.lower() for word in ("机器人", "bot", "你")):
                probability = min(1.0, probability + 0.25)
            if now_ms - int(session.get("last_reply_at") or 0) < config.recent_reply_suppress_ms:
                probability *= 0.3
            should_reply = random.random() < probability
        else:
            in_cooldown = (
                session.get("last_reply_sender") == sender_id
                and now_ms - int(session.get("last_reply_at") or 0) < config.cooldown_ms
            )
            keyword_hit = any(keyword.lower() in text.lower() for keyword in config.keywords if keyword)
            if keyword_hit and not in_cooldown:
                client = None
                try:
                    client = service.build_llm_client(db, config)
                except PluginTextGenerationError:
                    client = None
                should_reply = service.judge_should_reply(client, config, text) if client else keyword_hit
                if not should_reply and config.dismiss_with_sticker_chance > 0 and random.random() < config.dismiss_with_sticker_chance:
                    sticker = _send_sticker(store, session, text=text)
                    service.save_session(store, context, session)
                    return service.make_result(ok=True, status="dismissed", message="贴图回怼", replies=[sticker] if sticker else [], consumed=True)
            elif config.random_reply_chance > 0 and random.random() < config.random_reply_chance:
                client = None
                try:
                    client = service.build_llm_client(db, config)
                except PluginTextGenerationError:
                    client = None
                should_reply = service.judge_should_reply(client, config, text) if client else False
            else:
                service.save_session(store, context, session)
                return PluginExecutionResult(ok=True, status="ignored", message="未命中回复条件")

    if not should_reply:
        service.save_session(store, context, session)
        return PluginExecutionResult(ok=True, status="ignored", message="本轮不回复")

    try:
        client = service.build_llm_client(db, config)
    except PluginTextGenerationError as exc:
        service.save_session(store, context, session)
        return service.make_result(ok=False, status="llm_not_configured", message=str(exc), replies=[text_reply("模型服务暂不可用，请稍后再试。")])

    roast_target = _roast_target(text, is_mentioned)
    cp_pair = service.detect_cp(session) if config.enable_cp_detect else None
    topic = _topic_active(session, sender_id, config)
    system_prompt, user_prompt = service.build_reply_prompt(
        store,
        config,
        sender_id=sender_id,
        sender_name=sender_name,
        text=text,
        is_mentioned=is_mentioned,
        is_master=is_admin,
        cp_pair=cp_pair,
        topic=topic,
    )
    if roast_target:
        system_prompt += f"\n\n[强制骂人指令：用户要求你去骂 {roast_target}，30-60字，语气凶狠，必须带至少一个脏词，直接开骂，不要解释或道歉。]"
        user_prompt = f"去骂 {roast_target}：{text[: config.max_message_length]}"

    try:
        raw = service.generate_text(
            client,
            config,
            user_prompt=user_prompt,
            system_prompt=system_prompt,
            max_tokens=300,
            temperature=0.9,
        )
    except PluginTextGenerationError:
        service.save_session(store, context, session)
        return service.make_result(ok=False, status="llm_failed", message="模型调用失败", replies=[text_reply("脑子卡住了，等会儿再说。")])

    reply = service.clean_reply(raw, config.max_reply_chars)
    if not reply:
        reply = random.choice(["在的", "说", "嗯？", "咋了", "干嘛"])
    if roast_target and reply and roast_target not in reply:
        reply = f"{roast_target}，{reply}"

    score, summary = service.score_interaction(client, config, text, reply)
    if score > 0:
        service.update_mood(store, {"happy": score * 2, "calm": score, "confident": score, "energetic": score // 2})
    elif score < 0:
        service.update_mood(store, {"happy": score, "calm": score // 2, "energetic": score // 3, "confident": score // 3})
    service.update_grudge(
        store,
        sender_id,
        sender_name,
        text,
        str(context.conversation_id),
        score,
        summary,
        config,
    )

    session["last_reply_at"] = now_ms
    session["last_reply_sender"] = sender_id
    session["topic"] = {
        "sender_id": sender_id,
        "last_user": text[:100],
        "last_bot": reply[:100],
        "reply_count": int((topic or {}).get("reply_count") or 0) + 1,
        "updated_at": now_ms,
    }
    replies: list[Mapping[str, Any]] = [text_reply(reply)]
    if config.sticker_chance > 0 and random.random() < config.sticker_chance:
        sticker = _send_sticker(store, session, text=text + " " + reply)
        if sticker:
            replies.append(sticker)
    service.save_session(store, context, session)
    return service.make_result(ok=True, status="completed", message="已回复", replies=replies, consumed=True)


def execute_scheduled_action(db: Any, request: PluginExecutionRequest) -> PluginExecutionResult:
    if request.action != "tick":
        return execute_action(request)
    context = request.context
    if context is None:
        return PluginExecutionResult(ok=True, status="ignored", message="缺少上下文")
    config = service.load_config(request.config)
    if not config.enabled or not config.enable_mood_system:
        return PluginExecutionResult(ok=True, status="ignored", message="未启用")
    store = PluginStateStore(db, context)
    service.save_mood(store, service.apply_mood_decay(service.load_mood(store)))
    return PluginExecutionResult(ok=True, status="completed", message="情绪已衰减")

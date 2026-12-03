"""rCodex TaskBot 插件业务逻辑：需求收集池、群消息汇总、任务交互与定时进度回发。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import re
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.markdown_to_image import render_markdown_html
from app.core.tenant_context import require_tenant_id
from app.core.time import now_shanghai
from app.models.entities import BotPlugin, Channel, Conversation, TaskJob
from app.services.message_view import REFER_LABELS, parse_quote_payload
from app.services.outbound_batch import enqueue_outbound_job
from app.services.plugin_runtime.contracts import (
    PluginExecutionContext,
    PluginExecutionRequest,
    PluginExecutionResult,
)
from app.services.plugin_runtime.http_client import PluginHttpClient
from app.services.plugin_runtime.messages import PluginMessageAccessError, PluginMessageReader
from app.services.plugin_runtime.replies import image_reply, text_reply
from app.services.plugin_runtime.state_store import PluginStateStore
from app.services.web_screenshots import ScreenshotError, ScreenshotRequest, capture_screenshot


def _load_local_module(name: str):
    """按当前插件目录加载同级模块，不触发平台禁止的顶层 `plugins` 导入。"""

    module_path = Path(__file__).with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"{__name__}_{name}", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载插件模块: {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_client_module = _load_local_module("client")
RCodexTaskBotClient = _client_module.RCodexTaskBotClient
RCodexTaskBotError = _client_module.RCodexTaskBotError
normalize_base_url = _client_module.normalize_base_url
normalize_bot_id = _client_module.normalize_bot_id
resolve_hook_token = _client_module.resolve_hook_token


PLUGIN_CODE = "rcodex_taskbot"
BACKLOG_NAMESPACE = "backlog"
TASKS_NAMESPACE = "tasks"
ACTIVE_REGISTRY_KEY = "active_registry"
MAX_BACKLOG_ITEMS = 50
MAX_ACTIVE_TASKS = 40
MAX_CONTEXT_CHARS = 36_000
MAX_CHAT_TEXT_CHARS = 3_200
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
TASK_ID_PATTERN = re.compile(r"^#?(tb_[A-Za-z0-9_-]{4,64})$")
STATUS_LABELS = {
    "queued": "排队中",
    "analyzing": "分析中",
    "awaiting_confirmation": "待确认方案",
    "queued_execute": "等待执行",
    "running": "执行中",
    "executing": "研发执行中",
    "waiting_approval": "等待权限审批",
    "completed": "已完成",
    "failed": "执行失败",
    "cancelled": "已取消",
}


def backlog_key(conversation_id: int) -> str:
    return f"conv_{int(conversation_id)}"


def conversation_state_key(conversation_id: int) -> str:
    return f"latest_{int(conversation_id)}"


def is_admin_sender(config: Mapping[str, Any], sender_id: str | None) -> tuple[bool, str]:
    """严格基于平台可信 sender_id 白名单校验管理员权限，绝不使用可随意修改的群昵称。"""

    raw_admins = config.get("admin_sender_ids")
    admins = [str(item).strip() for item in (raw_admins if isinstance(raw_admins, list) else []) if str(item).strip()]
    if not admins:
        return False, "尚未配置管理员白名单（admin_sender_ids），请在 Fulcrum 插件设置中先添加管理员 sender_id。"
    normalized_sender = str(sender_id or "").strip()
    if not normalized_sender or normalized_sender not in admins:
        return False, "仅群管理员白名单成员可执行此研发指令。"
    return True, ""


def extract_quoted_entry(payload: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """提取触发消息引用的原发送人与原文，支持微信 XML 与已结构化的 quote_payload。"""

    normalized_event = payload.get("normalized_event") if isinstance(payload.get("normalized_event"), Mapping) else {}
    details = normalized_event.get("details") if isinstance(normalized_event.get("details"), Mapping) else {}
    quote = details.get("quote_payload") if isinstance(details.get("quote_payload"), Mapping) else None
    if quote is None:
        quote = parse_quote_payload(payload.get("content")) or parse_quote_payload(details.get("content_xml"))
    if not isinstance(quote, Mapping):
        return None, None

    sender = re.sub(r"\s+", " ", str(quote.get("ref_name") or quote.get("sender_name") or "")).strip() or None
    ref_type = int(quote.get("ref_type") or 0) if str(quote.get("ref_type") or "").isdigit() else 0
    raw_ref = re.sub(r"\s+", " ", str(quote.get("ref_content") or quote.get("content") or "")).strip()
    if ref_type in REFER_LABELS:
        content = REFER_LABELS[ref_type]
    elif raw_ref.startswith("<"):
        content = "[引用消息]"
    else:
        content = raw_ref or None
    return sender, content


def extract_sender_name(payload: Mapping[str, Any], context: PluginExecutionContext) -> str:
    """从可信事件详情读取展示名用于记录与回传，权限校验仍只看 context.sender_id。"""

    normalized_event = payload.get("normalized_event") if isinstance(payload.get("normalized_event"), Mapping) else {}
    sender = normalized_event.get("sender") if isinstance(normalized_event.get("sender"), Mapping) else {}
    name = str(sender.get("name") or sender.get("display_name") or "").strip()
    return name or str(context.sender_id or "管理员")


def build_client(
    config: Mapping[str, Any],
    *,
    bot_id_override: str = "",
    http_client: PluginHttpClient | None = None,
) -> tuple[RCodexTaskBotClient, str]:
    """根据当前生效配置构造对应小助手的 rCodex Hook 客户端。"""

    bot_id = normalize_bot_id(bot_id_override or config.get("bot_id"))
    base_url = normalize_base_url(config.get("rcodex_base_url"))
    token = resolve_hook_token(config.get("hook_token"), bot_id)
    return RCodexTaskBotClient(base_url=base_url, hook_token=token, http_client=http_client), bot_id


def parse_task_id_and_rest(args_text: str) -> tuple[str | None, str]:
    """解析命令参数中可选的任务单号与后续说明，允许管理员省略单号操作本群最近任务。"""

    cleaned = str(args_text or "").strip()
    if not cleaned:
        return None, ""
    first, _, rest = cleaned.partition(" ")
    matched = TASK_ID_PATTERN.match(first.strip())
    if matched:
        return matched.group(1), rest.strip()
    return None, cleaned


def handle_collect_requirement(
    db: Session,
    request: PluginExecutionRequest,
    *,
    kind: str,
    args_text: str,
) -> PluginExecutionResult:
    """收录管理员引用或直接说明的需求/Bug 到本群待办池。"""

    context = request.context
    if context is None or not context.conversation_id:
        return PluginExecutionResult(ok=False, status="missing_context", message="缺少会话上下文")

    allowed, deny_reason = is_admin_sender(request.config, context.sender_id)
    if not allowed:
        return PluginExecutionResult(ok=True, status="forbidden", message="无权限", output={"replies": [text_reply(deny_reason)]})

    quoted_sender, quoted_content = extract_quoted_entry(request.payload)
    note = args_text.strip()
    if not quoted_content and not note:
        return PluginExecutionResult(
            ok=True,
            status="invalid_input",
            message="缺少需求内容",
            output={"replies": [text_reply("请引用群里的一条需求/Bug 消息后回复「记需求」或「记bug」，也可以直接写：记需求 <内容>")]},
        )

    store = PluginStateStore(db, context)
    key = backlog_key(context.conversation_id)
    data = store.get(BACKLOG_NAMESPACE, key) or {"items": []}
    items = list(data.get("items") or [])
    if len(items) >= MAX_BACKLOG_ITEMS:
        return PluginExecutionResult(
            ok=True,
            status="backlog_full",
            message="待办池已满",
            output={"replies": [text_reply(f"本群需求收集池已满（{MAX_BACKLOG_ITEMS} 条），请先发送「研发分析」汇总处理或「清空需求」。")]},
        )

    now_iso = now_shanghai().isoformat()
    entry = {
        "seq": len(items) + 1,
        "kind": kind,
        "recorded_by": extract_sender_name(request.payload, context),
        "quoted_sender": quoted_sender,
        "quoted_content": (quoted_content or "")[:1000],
        "note": note[:1000],
        "created_at": now_iso,
    }
    items.append(entry)
    store.put(BACKLOG_NAMESPACE, key, {"items": items, "updated_at": now_iso}, ttl_seconds=14 * 24 * 3600)

    label = "Bug" if kind == "bug" else "需求"
    preview = quoted_content or note
    if len(preview) > 80:
        preview = f"{preview[:79]}…"
    reply = f"已收录第 {len(items)} 条{label}：{preview}\n发送「研发分析」可一键汇总群内需求并交给小助手评估方案。"
    return PluginExecutionResult(ok=True, status="completed", message="已收录", output={"replies": [text_reply(reply)]})


def handle_list_backlog(db: Session, request: PluginExecutionRequest) -> PluginExecutionResult:
    """列出当前群已收录但尚未完成消费的需求与 Bug 池。"""

    context = request.context
    if context is None or not context.conversation_id:
        return PluginExecutionResult(ok=False, status="missing_context", message="缺少会话上下文")

    store = PluginStateStore(db, context)
    data = store.get(BACKLOG_NAMESPACE, backlog_key(context.conversation_id)) or {}
    items = list(data.get("items") or [])
    if not items:
        return PluginExecutionResult(
            ok=True,
            status="completed",
            message="空列表",
            output={"replies": [text_reply("当前群需求池为空。引用消息回复「记需求」或「记bug」即可收录。")]},
        )

    lines = [f"本群已收录 {len(items)} 条需求/Bug："]
    for idx, item in enumerate(items, start=1):
        tag = "Bug" if item.get("kind") == "bug" else "需求"
        parts = []
        if item.get("quoted_content"):
            who = f"{item['quoted_sender']}: " if item.get("quoted_sender") else ""
            parts.append(f"{who}{item['quoted_content']}")
        if item.get("note"):
            parts.append(f"说明: {item['note']}")
        lines.append(f"{idx}. [{tag}] {' | '.join(parts)}")
    lines.append("\n管理员可发送「研发分析」一键汇总分析，或发送「清空需求」重置。")
    return PluginExecutionResult(ok=True, status="completed", message="已列出", output={"replies": [text_reply("\n".join(lines)[:MAX_CHAT_TEXT_CHARS])]})


def handle_clear_backlog(db: Session, request: PluginExecutionRequest) -> PluginExecutionResult:
    """清空本群待办需求池。"""

    context = request.context
    if context is None or not context.conversation_id:
        return PluginExecutionResult(ok=False, status="missing_context", message="缺少会话上下文")
    allowed, deny_reason = is_admin_sender(request.config, context.sender_id)
    if not allowed:
        return PluginExecutionResult(ok=True, status="forbidden", message="无权限", output={"replies": [text_reply(deny_reason)]})

    PluginStateStore(db, context).delete(BACKLOG_NAMESPACE, backlog_key(context.conversation_id))
    return PluginExecutionResult(ok=True, status="completed", message="已清空", output={"replies": [text_reply("已清空本群需求收集池。")]})


def _collect_group_context(
    db: Session,
    context: PluginExecutionContext,
    config: Mapping[str, Any],
    backlog_items: list[dict[str, Any]],
) -> tuple[str, int]:
    """把本群需求池与近期群聊消息（含引用）整理为结构化上下文，并限制总体积。"""

    sections: list[str] = []
    if backlog_items:
        lines = ["### 管理员已标记的群内需求与 Bug 池"]
        for idx, item in enumerate(backlog_items, start=1):
            tag = "Bug" if item.get("kind") == "bug" else "需求"
            detail_parts = []
            if item.get("quoted_content"):
                who = f"{item['quoted_sender']}: " if item.get("quoted_sender") else ""
                detail_parts.append(f"原消息({who}{item['quoted_content']})")
            if item.get("note"):
                detail_parts.append(f"管理员备注({item['note']})")
            lines.append(f"{idx}. [{tag}] {'；'.join(detail_parts)} (记录时间: {item.get('created_at', '')})")
        sections.append("\n".join(lines))

    recent_count = 0
    if str(context.chat_type or "").lower() == "group":
        hours = max(1, min(168, int(config.get("history_hours") or 24)))
        limit = max(20, min(2000, int(config.get("max_history_messages") or 300)))
        end_at = now_shanghai() + timedelta(seconds=2)
        start_at = end_at - timedelta(hours=hours)
        try:
            batch = PluginMessageReader(db, context).read(
                start_at=start_at,
                end_at=end_at,
                limit=limit,
                include_quotes=True,
            )
            recent_count = batch.total
            if batch.messages:
                msg_lines = [f"### 最近 {hours} 小时群聊记录（共 {batch.total} 条，含引用回复）"]
                for record in batch.messages:
                    ts = record.created_at.strftime("%m-%d %H:%M")
                    msg_lines.append(f"[{ts}] {record.formatted_text}")
                sections.append("\n".join(msg_lines))
        except PluginMessageAccessError:
            pass

    combined = "\n\n".join(sections).strip()
    if len(combined) > MAX_CONTEXT_CHARS:
        combined = f"{combined[:MAX_CONTEXT_CHARS - 30]}\n\n（上下文过长，已截断尾部历史）"
    return combined, recent_count


def _register_active_task(
    store: PluginStateStore,
    *,
    task: Mapping[str, Any],
    bot_id: str,
    context: PluginExecutionContext,
    backlog_watermark_at: str,
) -> None:
    """登记本绑定下处于活跃/待确认状态的任务单，供定时轮询与快捷命令使用。"""

    task_id = str(task.get("id") or "").strip()
    if not task_id or not context.conversation_id or not context.channel_id:
        return
    now_iso = now_shanghai().isoformat()
    registry = store.get(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY) or {"tasks": {}}
    tasks_map = dict(registry.get("tasks") or {})

    # 限制活跃注册表容量，避免长期不清理触发单条 64 KiB 状态上限。
    if len(tasks_map) >= MAX_ACTIVE_TASKS and task_id not in tasks_map:
        oldest_key = min(tasks_map.keys(), key=lambda key: str(tasks_map[key].get("updated_at") or ""))
        tasks_map.pop(oldest_key, None)

    tasks_map[task_id] = {
        "task_id": task_id,
        "bot_id": bot_id,
        "conversation_id": int(context.conversation_id),
        "channel_id": int(context.channel_id),
        "title": str(task.get("title") or "")[:120],
        "status": str(task.get("status") or "queued"),
        "last_notified_status": "",
        "pending_approval_id": "",
        "backlog_watermark_at": backlog_watermark_at,
        "updated_at": now_iso,
    }
    store.put(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY, {"tasks": tasks_map, "updated_at": now_iso}, ttl_seconds=7 * 24 * 3600)
    store.put(
        TASKS_NAMESPACE,
        conversation_state_key(context.conversation_id),
        {"task_id": task_id, "bot_id": bot_id, "status": str(task.get("status") or "queued"), "updated_at": now_iso},
        ttl_seconds=7 * 24 * 3600,
    )


def handle_dispatch_task(
    db: Session,
    request: PluginExecutionRequest,
    *,
    command_name: str,
    args_text: str,
    http_client: PluginHttpClient | None = None,
) -> PluginExecutionResult:
    """汇总本群需求池与近期群聊记录，向 rCodex 小助手派发分析或执行任务。"""

    context = request.context
    if context is None or not context.conversation_id:
        return PluginExecutionResult(ok=False, status="missing_context", message="缺少会话上下文")

    allowed, deny_reason = is_admin_sender(request.config, context.sender_id)
    if not allowed:
        return PluginExecutionResult(ok=True, status="forbidden", message="无权限", output={"replies": [text_reply(deny_reason)]})

    try:
        client, bot_id = build_client(request.config, http_client=http_client)
    except RCodexTaskBotError as exc:
        return PluginExecutionResult(ok=False, status="invalid_config", message=str(exc), output={"replies": [text_reply(str(exc))]})

    store = PluginStateStore(db, context)
    backlog_data = store.get(BACKLOG_NAMESPACE, backlog_key(context.conversation_id)) or {}
    backlog_items = list(backlog_data.get("items") or [])
    quoted_sender, quoted_content = extract_quoted_entry(request.payload)
    extra_note = args_text.strip()
    if quoted_content:
        quote_line = f"管理员本次引用消息（{quoted_sender or '群成员'}）：{quoted_content}"
        extra_note = f"{extra_note}\n{quote_line}".strip() if extra_note else quote_line

    is_dev_analysis = command_name == "研发分析"
    context_text, recent_count = _collect_group_context(db, context, request.config, backlog_items)
    if is_dev_analysis:
        prompt = extra_note or "请汇总整理群内的所有需求与 Bug，结合代码仓库和知识库去重归类，输出优先级（P0/P1/P2）与可执行技术方案，等待管理员确认后再研发。"
        if not context_text and not extra_note:
            return PluginExecutionResult(
                ok=True,
                status="empty",
                message="没有可汇总的内容",
                output={"replies": [text_reply("当前群需求池与近期群聊都没有可分析的内容，请先引用消息「记需求/记bug」或在「研发分析」后附带说明。")]},
            )
    else:
        prompt = extra_note
        if not prompt:
            return PluginExecutionResult(
                ok=True,
                status="invalid_input",
                message="缺少指令内容",
                output={"replies": [text_reply("请在「小助手」后面输入具体任务说明，或使用「研发分析」自动汇总群需求。")]},
            )

    watermark = now_shanghai().isoformat()
    idempotency_key = f"fulcrum-{context.channel_id or 0}-{context.message_id or watermark}"
    source = {
        "platform": "fulcrum",
        "channel": str(context.channel_type or ""),
        "conversationId": str(request.payload.get("conversation_external_id") or context.conversation_id),
        "senderId": str(context.sender_id or ""),
        "senderName": extract_sender_name(request.payload, context),
        "messageId": str(context.message_id or ""),
    }

    try:
        resp = client.submit_task(
            bot_id=bot_id,
            prompt=prompt,
            context=context_text,
            mode="plan-then-execute" if is_dev_analysis else "",
            idempotency_key=idempotency_key,
            callback_url=str(request.config.get("webhook_callback_url") or "").strip(),
            source=source,
        )
    except RCodexTaskBotError as exc:
        return PluginExecutionResult(ok=False, status="upstream_error", message=str(exc), output={"replies": [text_reply(f"派发任务失败：{exc}")]})

    task = resp.get("task") if isinstance(resp.get("task"), Mapping) else {}
    task_id = str(task.get("id") or "").strip()
    _register_active_task(store, task=task, bot_id=bot_id, context=context, backlog_watermark_at=watermark)

    reply = (
        f"已交给小助手「{bot_id}」处理，任务单号：{task_id}\n"
        f"本次汇总：标记需求/Bug {len(backlog_items)} 条，近期群聊 {recent_count} 条。\n"
        "分析或执行完成后会自动推送到本群，也可随时发送「任务状态」查询进度。"
    )
    return PluginExecutionResult(ok=True, status="completed", message="任务已提交", output={"replies": [text_reply(reply)]})


def _resolve_target_task(
    store: PluginStateStore,
    *,
    conversation_id: int,
    explicit_task_id: str | None,
    default_bot_id: str,
) -> tuple[str | None, str, dict[str, Any] | None]:
    """定位本次操作对应的任务单号与小助手 ID（未指定单号时自动取本群最近活跃任务）。"""

    registry = store.get(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY) or {}
    tasks_map = dict(registry.get("tasks") or {})
    if explicit_task_id:
        entry = tasks_map.get(explicit_task_id)
        if isinstance(entry, dict) and int(entry.get("conversation_id") or 0) == int(conversation_id):
            return explicit_task_id, str(entry.get("bot_id") or default_bot_id), entry
        return explicit_task_id, default_bot_id, None

    latest = store.get(TASKS_NAMESPACE, conversation_state_key(conversation_id)) or {}
    task_id = str(latest.get("task_id") or "").strip() or None
    if task_id:
        entry = tasks_map.get(task_id)
        bot_id = str((entry or {}).get("bot_id") or latest.get("bot_id") or default_bot_id)
        return task_id, bot_id, entry if isinstance(entry, dict) else None
    return None, default_bot_id, None


def handle_task_decision(
    db: Session,
    request: PluginExecutionRequest,
    *,
    action: str,
    args_text: str,
    http_client: PluginHttpClient | None = None,
) -> PluginExecutionResult:
    """处理群管理员的确认执行、重新分析、取消任务、远程审批与状态查询。"""

    context = request.context
    if context is None or not context.conversation_id:
        return PluginExecutionResult(ok=False, status="missing_context", message="缺少会话上下文")

    if action != "status":
        allowed, deny_reason = is_admin_sender(request.config, context.sender_id)
        if not allowed:
            return PluginExecutionResult(ok=True, status="forbidden", message="无权限", output={"replies": [text_reply(deny_reason)]})

    store = PluginStateStore(db, context)
    explicit_task_id, rest_note = parse_task_id_and_rest(args_text)
    default_bot_id = str(request.config.get("bot_id") or "").strip().lower()
    task_id, bot_id, active_entry = _resolve_target_task(
        store,
        conversation_id=context.conversation_id,
        explicit_task_id=explicit_task_id,
        default_bot_id=default_bot_id,
    )
    if not task_id:
        return PluginExecutionResult(
            ok=True,
            status="not_found",
            message="未找到任务单",
            output={"replies": [text_reply("当前群没有正在处理的任务单，请先发送「研发分析」或指定任务单号（如：任务状态 tb_xxx）。")]},
        )

    try:
        client, resolved_bot_id = build_client(request.config, bot_id_override=bot_id, http_client=http_client)
    except RCodexTaskBotError as exc:
        return PluginExecutionResult(ok=False, status="invalid_config", message=str(exc), output={"replies": [text_reply(str(exc))]})

    operator = extract_sender_name(request.payload, context)
    try:
        if action == "status":
            resp = client.get_task(bot_id=resolved_bot_id, task_id=task_id)
            task = resp.get("task") if isinstance(resp.get("task"), Mapping) else {}
            replies = format_task_replies(task, render_as_image=bool(request.config.get("render_as_image")), title_prefix="任务最新进度")
            return PluginExecutionResult(ok=True, status="completed", message="已查询", output={"replies": replies})

        if action == "confirm":
            resp = client.confirm_task(bot_id=resolved_bot_id, task_id=task_id, note=rest_note, operator=operator)
            task = resp.get("task") if isinstance(resp.get("task"), Mapping) else {}
            _touch_active_task_status(store, task_id=task_id, status=str(task.get("status") or "queued_execute"), reset_notified=True)
            note_tip = f"\n确认意见：{rest_note}" if rest_note else ""
            reply = f"已确认方案，小助手「{resolved_bot_id}」开始执行研发（单号：{task_id}）。{note_tip}\n完成后将自动汇报结果到本群。"
            return PluginExecutionResult(ok=True, status="completed", message="已确认", output={"replies": [text_reply(reply)]})

        if action == "revise":
            if not rest_note:
                return PluginExecutionResult(
                    ok=True,
                    status="invalid_input",
                    message="缺少修改意见",
                    output={"replies": [text_reply("请在「重新分析」后附上修改意见，例如：重新分析 优先修复登录超时，导出功能放下一期")]},
                )
            resp = client.revise_task(bot_id=resolved_bot_id, task_id=task_id, note=rest_note, operator=operator)
            task = resp.get("task") if isinstance(resp.get("task"), Mapping) else {}
            _touch_active_task_status(store, task_id=task_id, status=str(task.get("status") or "queued"), reset_notified=True)
            reply = f"已将修改意见发给小助手「{resolved_bot_id}」重新分析（单号：{task_id}），新方案生成后会自动发回本群。"
            return PluginExecutionResult(ok=True, status="completed", message="已重析", output={"replies": [text_reply(reply)]})

        if action == "cancel":
            client.cancel_task(bot_id=resolved_bot_id, task_id=task_id, note=rest_note, operator=operator)
            _remove_active_task(store, task_id=task_id)
            return PluginExecutionResult(ok=True, status="completed", message="已取消", output={"replies": [text_reply(f"已取消任务单 {task_id}。")]})

        if action in {"approve", "reject"}:
            approval_id = str((active_entry or {}).get("pending_approval_id") or "").strip()
            if not approval_id:
                detail = client.get_task(bot_id=resolved_bot_id, task_id=task_id).get("task") or {}
                pending = detail.get("pendingApproval") if isinstance(detail, Mapping) else None
                approval_id = str((pending or {}).get("approvalId") or "").strip()
            if not approval_id:
                return PluginExecutionResult(
                    ok=True,
                    status="no_approval",
                    message="无待处理审批",
                    output={"replies": [text_reply(f"任务单 {task_id} 当前没有待处理的权限审批。")]},
                )
            decision = "approved" if action == "approve" else "rejected"
            client.resolve_approval(
                bot_id=resolved_bot_id,
                task_id=task_id,
                approval_id=approval_id,
                decision=decision,
                note=f"fulcrum-group:{operator}",
            )
            _touch_active_task_status(store, task_id=task_id, status="executing", reset_notified=True)
            label = "允许执行" if decision == "approved" else "拒绝执行"
            return PluginExecutionResult(ok=True, status="completed", message="审批已提交", output={"replies": [text_reply(f"已对任务单 {task_id} 提交审批决策：{label}。")]})
    except RCodexTaskBotError as exc:
        return PluginExecutionResult(ok=False, status="upstream_error", message=str(exc), output={"replies": [text_reply(f"操作失败：{exc}")]})

    return PluginExecutionResult(ok=False, status="unsupported", message="不支持的操作")


def _touch_active_task_status(store: PluginStateStore, *, task_id: str, status: str, reset_notified: bool = False) -> None:
    registry = store.get(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY) or {}
    tasks_map = dict(registry.get("tasks") or {})
    entry = tasks_map.get(task_id)
    if not isinstance(entry, dict):
        return
    entry = dict(entry)
    entry["status"] = status
    entry["updated_at"] = now_shanghai().isoformat()
    if reset_notified:
        entry["last_notified_status"] = ""
        entry["pending_approval_id"] = ""
    tasks_map[task_id] = entry
    store.put(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY, {"tasks": tasks_map, "updated_at": entry["updated_at"]}, ttl_seconds=7 * 24 * 3600)


def _remove_active_task(store: PluginStateStore, *, task_id: str) -> None:
    registry = store.get(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY) or {}
    tasks_map = dict(registry.get("tasks") or {})
    if task_id in tasks_map:
        tasks_map.pop(task_id, None)
        store.put(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY, {"tasks": tasks_map, "updated_at": now_shanghai().isoformat()}, ttl_seconds=7 * 24 * 3600)


def _consume_backlog_before(store: PluginStateStore, *, conversation_id: int, watermark_at: str) -> None:
    """任务研发完成后，仅清理该任务派发之前收录的条目，保留研发期间群里新收集的需求。"""

    if not watermark_at:
        return
    key = backlog_key(conversation_id)
    data = store.get(BACKLOG_NAMESPACE, key) or {}
    items = list(data.get("items") or [])
    if not items:
        return
    remaining = [item for item in items if str(item.get("created_at") or "") > watermark_at]
    if not remaining:
        store.delete(BACKLOG_NAMESPACE, key)
    else:
        store.put(BACKLOG_NAMESPACE, key, {"items": remaining, "updated_at": now_shanghai().isoformat()}, ttl_seconds=14 * 24 * 3600)


def _render_markdown_image_base64(md_text: str) -> str | None:
    """可选使用平台公共 Kitesurf 截图服务渲染长方案为图片，异常时返回 None 由调用方安全降级纯文本。"""

    try:
        # 使用同步 HTML 渲染，避免在 FastAPI 异步回调或已有事件循环线程中触发 asyncio.run 冲突。
        html = render_markdown_html(md_text)
        image = capture_screenshot(ScreenshotRequest(html=html, width=840, full_page=True))
        return base64.b64encode(image.content).decode("ascii")
    except (ScreenshotError, RuntimeError, ValueError, OSError):
        return None


def _build_task_markdown_and_text(task: Mapping[str, Any], *, title_prefix: str = "") -> tuple[str, str]:
    """统一构造任务进度/方案/交付的 Markdown 与群纯文本内容。"""

    task_id = str(task.get("id") or "")
    status = str(task.get("status") or "")
    status_label = STATUS_LABELS.get(status, status)
    title = str(task.get("title") or "任务单")
    header = f"{title_prefix}：{title}" if title_prefix else title

    lines = [f"【{status_label}】{header}", f"任务单号：{task_id}"]
    if task.get("gitBranch"):
        lines.append(f"研发分支：{task['gitBranch']}")

    md_sections = [f"# {header}", f"- **状态**：{status_label}", f"- **单号**：`{task_id}`"]
    if task.get("gitBranch"):
        md_sections.append(f"- **分支**：`{task['gitBranch']}`")

    if status == "awaiting_confirmation":
        plan = str(task.get("planMarkdown") or task.get("planSummary") or "").strip()
        if plan:
            lines.append("\n" + plan)
            md_sections.append("\n## 分析与方案\n" + plan)
        footer = "管理员可回复：\n• 确认执行（可附补充要求，如：确认执行 先只做 P0）\n• 重新分析 <修改意见>\n• 取消任务"
        lines.append("\n" + footer)
        md_sections.append("\n---\n" + footer)
    elif status == "waiting_approval":
        approval = task.get("pendingApproval") if isinstance(task.get("pendingApproval"), Mapping) else {}
        summary = str(approval.get("summary") or "需要管理员授权继续执行")
        command = str(approval.get("command") or "").strip()
        lines.append(f"\n审批说明：{summary}")
        if command:
            lines.append(f"待执行命令：{command}")
        lines.append("\n管理员可回复「允许审批」或「拒绝审批」。")
        md_sections.append(f"\n## 等待权限审批\n- {summary}")
    elif status == "completed":
        result = str(task.get("resultMarkdown") or task.get("resultSummary") or "研发任务已完成。").strip()
        changed = [str(item) for item in (task.get("changedFiles") or []) if str(item).strip()]
        lines.append("\n" + result)
        md_sections.append("\n## 交付结果\n" + result)
        if changed:
            shown = changed[:15]
            suffix = f"\n…等共 {len(changed)} 个文件" if len(changed) > 15 else ""
            file_block = "\n".join(f"- {item}" for item in shown) + suffix
            lines.append("\n改动文件：\n" + file_block)
            md_sections.append("\n## 改动文件\n" + file_block)
    elif status == "failed":
        err = str(task.get("errorMessage") or "任务执行失败，请在 rCodex Console 查看详情。")
        lines.append(f"\n失败原因：{err}")
        md_sections.append(f"\n## 失败原因\n{err}")
    elif status == "cancelled":
        lines.append("\n该任务已取消。")
    else:
        lines.append("\n任务正在处理中，完成后会自动推送结果。")

    text_body = "\n".join(lines).strip()
    if len(text_body) > MAX_CHAT_TEXT_CHARS:
        text_body = f"{text_body[:MAX_CHAT_TEXT_CHARS - 28]}\n\n（正文较长已截断，完整内容请到 rCodex 查看）"
    return "\n".join(md_sections), text_body


def format_task_replies(task: Mapping[str, Any], *, render_as_image: bool = False, title_prefix: str = "") -> list[dict[str, Any]]:
    """生成标准平台回复列表（长报告按配置渲染图片并兜底纯文本）。"""

    md_text, text_body = _build_task_markdown_and_text(task, title_prefix=title_prefix)
    status = str(task.get("status") or "")
    if render_as_image and status in {"awaiting_confirmation", "completed"} and len(md_text) > 260:
        b64 = _render_markdown_image_base64(md_text)
        if b64:
            tip = (
                f"任务单 {task.get('id')} 方案已生成（见图）。管理员可回复「确认执行」「重新分析 <意见>」或「取消任务」。"
                if status == "awaiting_confirmation"
                else f"任务单 {task.get('id')} 已完成交付（见图）。"
            )
            return [image_reply(base64_data=b64), text_reply(tip)]
    return [text_reply(text_body)]


WEBHOOK_MAX_CLOCK_SKEW_SECONDS = 300
NOTIFY_STATUSES = {"awaiting_confirmation", "waiting_approval", "completed", "failed", "cancelled"}


def verify_webhook_signature(
    secret: str,
    timestamp: str,
    raw_body: str,
    signature: str,
    *,
    now_ts: float | None = None,
    max_skew_seconds: int = WEBHOOK_MAX_CLOCK_SKEW_SECONDS,
) -> tuple[bool, str]:
    """按 rCodex TaskBot 约定校验 HMAC-SHA256 签名与时间戳防重放窗口。"""

    clean_secret = str(secret or "").strip()
    if not clean_secret:
        return False, "尚未配置 webhook_secret，拒绝受理未验签回调"
    clean_ts = str(timestamp or "").strip()
    clean_sig = str(signature or "").strip()
    if not clean_ts or not clean_sig:
        return False, "缺少签名头 X-TaskBot-Timestamp 或 X-TaskBot-Signature"
    try:
        ts_val = int(clean_ts)
    except ValueError:
        return False, "时间戳格式无效"
    current = time.time() if now_ts is None else float(now_ts)
    if abs(current - ts_val) > max_skew_seconds:
        return False, "回调时间戳已超出防重放窗口"
    digest = hmac.new(
        clean_secret.encode("utf-8"),
        f"{clean_ts}\n{raw_body}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    expected = f"sha256={digest}"
    if not hmac.compare_digest(clean_sig, expected):
        return False, "Webhook HMAC 签名校验失败"
    return True, ""


def _apply_task_status_notification(
    db: Session,
    *,
    tenant_id: int,
    binding: BotPlugin,
    store: PluginStateStore,
    tasks_map: dict[str, Any],
    task_id: str,
    task: Mapping[str, Any],
    render_as_image: bool,
) -> tuple[bool, bool]:
    """统一处理单个任务单的状态推送、需求池清理与终态退场（实时 Webhook 与兜底轮询共用）。

    返回 `(notified, map_changed)`。
    """

    entry = tasks_map.get(task_id)
    if not isinstance(entry, dict):
        return False, False
    status = str(task.get("status") or "").strip()
    if not status:
        return False, False

    pending_approval = task.get("pendingApproval") if isinstance(task.get("pendingApproval"), Mapping) else {}
    approval_id = str(pending_approval.get("approvalId") or "").strip()
    notify_marker = f"{status}:{approval_id}" if status == "waiting_approval" else status
    should_notify = status in NOTIFY_STATUSES and entry.get("last_notified_status") != notify_marker

    notified = False
    changed = False
    conv_id = int(entry.get("conversation_id") or 0)

    if should_notify:
        conversation = db.get(Conversation, conv_id)
        channel = db.get(Channel, int(entry.get("channel_id") or 0))
        if (
            conversation is not None
            and channel is not None
            and int(conversation.bot_id) == int(binding.bot_id)
            and int(channel.bot_id) == int(binding.bot_id)
        ):
            normalized_task = dict(task)
            if not normalized_task.get("id"):
                normalized_task["id"] = task_id
            replies = format_task_replies(normalized_task, render_as_image=render_as_image)
            base_payload = {
                "external_id": str(conversation.external_id or "").strip(),
                "receiver_id": str(conversation.external_id or "").strip(),
                "chat_type": str(conversation.chat_type or "group"),
            }
            for idx, reply in enumerate(replies):
                payload = (
                    {**base_payload, "message_type": "image", "base64": reply["base64"]}
                    if reply.get("type") == "image"
                    else {**base_payload, "message_type": "text", "content": reply.get("content", "")}
                )
                dedupe_key = f"rcodex_taskbot:{task_id}:{notify_marker}:{idx}"
                existing_job = db.scalar(
                    select(TaskJob.id).where(TaskJob.tenant_id == tenant_id, TaskJob.dedupe_key == dedupe_key).limit(1)
                )
                if existing_job is not None:
                    continue
                try:
                    with db.begin_nested():
                        enqueue_outbound_job(
                            db,
                            conversation=conversation,
                            channel=channel,
                            payload=payload,
                            plugin_code=PLUGIN_CODE,
                            related_type="rcodex_taskbot",
                            related_id=int(binding.id),
                            priority=70,
                            dedupe_key=dedupe_key,
                        )
                except IntegrityError:
                    # 并发回调或轮询命中同一幂等键时跳过，不破坏外层事务。
                    continue
                except ValueError:
                    # 群级已关闭该插件时静默跳过，不阻塞其余群的任务同步。
                    break
            notified = True

        entry = dict(entry)
        entry["status"] = status
        entry["last_notified_status"] = notify_marker
        entry["pending_approval_id"] = approval_id
        entry["updated_at"] = now_shanghai().isoformat()
        tasks_map[task_id] = entry
        changed = True

        if status == "completed":
            _consume_backlog_before(store, conversation_id=conv_id, watermark_at=str(entry.get("backlog_watermark_at") or ""))

    if status in TERMINAL_STATUSES:
        tasks_map.pop(task_id, None)
        changed = True

    return notified, changed


def handle_webhook_event(db: Session, request: PluginExecutionRequest) -> PluginExecutionResult:
    """承接 rCodex TaskBot 实时出站 Webhook，验签后立即把方案、审批或交付结果推回原群。"""

    context = request.context
    if context is None:
        return PluginExecutionResult(ok=False, status="missing_context", message="缺少插件回调上下文")

    tenant_id = require_tenant_id()
    if int(context.tenant_id) != tenant_id:
        return PluginExecutionResult(ok=False, status="forbidden", message="租户上下文不一致")

    binding = db.get(BotPlugin, int(context.binding_id))
    if binding is None or int(binding.bot_id) != int(context.bot_id):
        return PluginExecutionResult(ok=False, status="forbidden", message="插件绑定无效")

    headers = request.payload.get("headers") if isinstance(request.payload.get("headers"), Mapping) else {}
    raw_body = str(request.payload.get("raw_body") or "")
    ok_sig, reason = verify_webhook_signature(
        str(request.config.get("webhook_secret") or ""),
        str(headers.get("x-taskbot-timestamp") or ""),
        raw_body,
        str(headers.get("x-taskbot-signature") or ""),
    )
    if not ok_sig:
        return PluginExecutionResult(ok=False, status="unauthorized", message=reason)

    envelope = request.payload.get("json_body")
    if not isinstance(envelope, Mapping):
        return PluginExecutionResult(ok=False, status="invalid_input", message="Webhook 负载不是合法 JSON 对象")

    event_name = str(envelope.get("event") or headers.get("x-taskbot-event") or "").strip()
    data = envelope.get("data") if isinstance(envelope.get("data"), Mapping) else {}
    if event_name == "taskbot.test":
        return PluginExecutionResult(
            ok=True,
            status="completed",
            message="rCodex Webhook 连通性与签名校验通过",
            output={"event": event_name},
        )

    task_id = str(data.get("taskId") or data.get("id") or "").strip()
    if not task_id:
        return PluginExecutionResult(ok=True, status="ignored", message="回调未包含任务单号，已忽略")

    store = PluginStateStore(db, context)
    registry = store.get(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY) or {}
    tasks_map = dict(registry.get("tasks") or {})
    if task_id not in tasks_map:
        # 非本绑定群聊派发的任务（例如控制台直接发起）直接确认接收，不向任意群广播。
        return PluginExecutionResult(
            ok=True,
            status="ignored",
            message="任务单不在当前绑定的活跃群任务列表中",
            output={"event": event_name, "task_id": task_id},
        )

    notified, changed = _apply_task_status_notification(
        db,
        tenant_id=tenant_id,
        binding=binding,
        store=store,
        tasks_map=tasks_map,
        task_id=task_id,
        task=data,
        render_as_image=bool(request.config.get("render_as_image")),
    )
    if changed:
        store.put(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY, {"tasks": tasks_map, "updated_at": now_shanghai().isoformat()}, ttl_seconds=7 * 24 * 3600)

    return PluginExecutionResult(
        ok=True,
        status="completed",
        message="已实时推送任务进度到群聊" if notified else "回调状态已记录（无需重复推送）",
        output={"event": event_name, "task_id": task_id, "notified": int(notified)},
    )


def poll_active_tasks(
    db: Session,
    request: PluginExecutionRequest,
    *,
    http_client: PluginHttpClient | None = None,
) -> PluginExecutionResult:
    """定时兜底轮询本绑定下活跃的 rCodex 任务单，防止 Webhook 偶发抖动漏推。"""

    context = request.context
    if context is None:
        return PluginExecutionResult(ok=False, status="missing_context", message="缺少插件定时执行上下文")
    if request.config.get("auto_poll_enabled", True) is not True:
        return PluginExecutionResult(ok=True, status="skipped", message="任务进度兜底轮询已关闭")

    tenant_id = require_tenant_id()
    if int(context.tenant_id) != tenant_id:
        return PluginExecutionResult(ok=False, status="tenant_mismatch", message="租户上下文不一致")

    binding = db.get(BotPlugin, int(context.binding_id))
    if binding is None or int(binding.bot_id) != int(context.bot_id):
        return PluginExecutionResult(ok=False, status="binding_invalid", message="插件绑定无效")

    store = PluginStateStore(db, context)
    registry = store.get(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY) or {}
    tasks_map = dict(registry.get("tasks") or {})
    if not tasks_map:
        return PluginExecutionResult(ok=True, status="idle", message="当前无活跃任务单")

    notified = 0
    checked = 0
    changed = False
    render_as_image = bool(request.config.get("render_as_image"))

    for task_id in list(tasks_map.keys()):
        entry = tasks_map.get(task_id)
        if not isinstance(entry, dict):
            tasks_map.pop(task_id, None)
            changed = True
            continue
        conv_id = int(entry.get("conversation_id") or 0)
        if context.conversation_id and conv_id != int(context.conversation_id):
            continue

        bot_id = str(entry.get("bot_id") or request.config.get("bot_id") or "").strip().lower()
        try:
            client, resolved_bot_id = build_client(request.config, bot_id_override=bot_id, http_client=http_client)
            resp = client.get_task(bot_id=resolved_bot_id, task_id=task_id)
            checked += 1
        except RCodexTaskBotError:
            continue

        task = resp.get("task") if isinstance(resp.get("task"), Mapping) else {}
        did_notify, did_change = _apply_task_status_notification(
            db,
            tenant_id=tenant_id,
            binding=binding,
            store=store,
            tasks_map=tasks_map,
            task_id=task_id,
            task=task,
            render_as_image=render_as_image,
        )
        if did_notify:
            notified += 1
        if did_change:
            changed = True

    if changed:
        store.put(TASKS_NAMESPACE, ACTIVE_REGISTRY_KEY, {"tasks": tasks_map, "updated_at": now_shanghai().isoformat()}, ttl_seconds=7 * 24 * 3600)

    # 兜底轮询未推送任何进度通知时返回 idle，仅在实际补推消息时计入一次有效调用。
    status = "completed" if notified > 0 else "idle"
    return PluginExecutionResult(
        ok=True,
        status=status,
        message=f"已轮询 {checked} 个任务单，推送 {notified} 条进度通知。",
        output={"checked": checked, "notified": notified, "remaining": len(tasks_map)},
    )


def help_text() -> str:
    return (
        "rCodex 任务小助手指令：\n"
        "1. 引用群消息回复「记需求」或「记bug」：收录到本群需求池\n"
        "2. 「需求列表」/「清空需求」：查看或清空已收录条目\n"
        "3. 「研发分析 [补充说明]」：汇总需求池与近期群聊，输出优先级与方案\n"
        "4. 「确认执行 [单号] [补充意见]」：批准方案并开始隔离分支研发\n"
        "5. 「重新分析 [单号] <修改意见>」：按新约束重出方案\n"
        "6. 「允许审批 / 拒绝审批 [单号]」：远程处理执行中的权限审批\n"
        "7. 「任务状态 [单号]」/「取消任务 [单号]」：查最新进度或取消\n"
        "8. 「小助手 <任务说明>」：按小助手默认模式直接派发任务"
    )

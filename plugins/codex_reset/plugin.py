"""Codex/GPT reset forecast plugin entrypoints."""
from __future__ import annotations

from typing import Any

from app.services.plugin_runtime.contracts import PluginExecutionRequest, PluginExecutionResult
from app.services.plugin_runtime.replies import standard_replies, text_reply
from plugins.codex_reset.service import (
    PLUGIN_CODE,
    execute_scheduled_action as _execute_scheduled_action,
    format_command_reply,
    load_config,
    resolve_operation,
    subscribe_direct,
    unsubscribe_direct,
)

CODE = PLUGIN_CODE
COMMANDS = ("重置预测", "codex重置", "gpt重置", "订阅重置", "取消订阅重置")


def execute_action(request: PluginExecutionRequest) -> PluginExecutionResult:
    config = load_config(request.config)
    if request.action == "reload":
        return PluginExecutionResult(
            ok=True,
            status="running",
            message="Codex 重置预测插件运行正常。",
            output={
                "api_base_url": config.api_base_url,
                "auto_push_enabled": config.auto_push_enabled,
                "poll_interval_seconds": config.poll_interval_seconds,
                "commands": list(COMMANDS),
            },
        )
    if request.action != "execute":
        return PluginExecutionResult(
            ok=False,
            status="unsupported",
            message=f"不支持的动作: {request.action}",
        )
    return _text_result(
        "发送「重置预测」即可查看当前 Codex 重置预测。",
        "query_ready",
    )


def execute_message_action(db: Any, request: PluginExecutionRequest) -> PluginExecutionResult:
    if request.action != "execute":
        return execute_action(request)
    operation = resolve_operation(request.payload)
    if operation == "subscribe":
        return subscribe_direct(db, request)
    if operation == "unsubscribe":
        return unsubscribe_direct(db, request)
    try:
        text = format_command_reply(request.config, db=db, context=request.context)
    except Exception as exc:  # noqa: BLE001 - command must always answer with a stable error
        return _text_result(
            f"Codex 重置预测暂时获取失败（{type(exc).__name__}），请稍后再试。",
            "query_failed",
        )
    return _text_result(text, "completed")


def execute_scheduled_action(db: Any, request: PluginExecutionRequest) -> PluginExecutionResult:
    return _execute_scheduled_action(db, request)


def _text_result(text: str, provider_status: str) -> PluginExecutionResult:
    return PluginExecutionResult(
        ok=True,
        status="completed",
        message=text,
        output={
            "provider_status": provider_status,
            "reply_text": text,
            "replies": standard_replies([text_reply(text)]),
        },
    )

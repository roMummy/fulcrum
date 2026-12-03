"""rCodex TaskBots 群聊桥接插件入口（100% 自包含目录插件，无平台强依赖）。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

from app.services.plugin_runtime.contracts import PluginExecutionRequest, PluginExecutionResult
from app.services.plugin_runtime.replies import text_reply


def _load_local_module(name: str):
    """按插件自身目录加载模块，遵守目录插件禁止导入顶层 `plugins` 的规范。"""

    module_path = Path(__file__).with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(f"{__name__}_{name}", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载插件模块: {name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_service = _load_local_module("service")


def execute_action(request: PluginExecutionRequest) -> PluginExecutionResult:
    """支持无状态重载健康检查，不产生外部请求或业务记录。"""

    if request.action == "reload":
        configured = bool(
            str(request.config.get("rcodex_base_url") or "").strip()
            and str(request.config.get("hook_token") or "").strip()
        )
        return PluginExecutionResult(
            ok=True,
            status="ready",
            message="rCodex 任务小助手插件已就绪。",
            output={"configured": configured},
        )
    return PluginExecutionResult(ok=False, status="unsupported", message="不支持此操作")


def execute_message_action(db: Any, request: PluginExecutionRequest) -> PluginExecutionResult:
    """处理群内或私聊中的需求收集、汇总分析、方案确认与审批命令。"""

    if request.action == "reload":
        return execute_action(request)
    if request.action != "execute":
        return PluginExecutionResult(ok=False, status="unsupported", message="不支持此操作")

    command_name = str(request.payload.get("command_name") or "").strip()
    args_text = str(request.payload.get("command_args") or "").strip()

    if command_name == "小助手帮助":
        return PluginExecutionResult(
            ok=True,
            status="completed",
            message="已返回帮助",
            output={"replies": [text_reply(_service.help_text())]},
        )
    if command_name in {"记需求", "收需求"}:
        return _service.handle_collect_requirement(db, request, kind="feature", args_text=args_text)
    if command_name == "记bug":
        return _service.handle_collect_requirement(db, request, kind="bug", args_text=args_text)
    if command_name == "需求列表":
        return _service.handle_list_backlog(db, request)
    if command_name == "清空需求":
        return _service.handle_clear_backlog(db, request)
    if command_name in {"研发分析", "小助手"}:
        return _service.handle_dispatch_task(db, request, command_name=command_name, args_text=args_text)
    if command_name == "确认执行":
        return _service.handle_task_decision(db, request, action="confirm", args_text=args_text)
    if command_name == "重新分析":
        return _service.handle_task_decision(db, request, action="revise", args_text=args_text)
    if command_name == "取消任务":
        return _service.handle_task_decision(db, request, action="cancel", args_text=args_text)
    if command_name == "允许审批":
        return _service.handle_task_decision(db, request, action="approve", args_text=args_text)
    if command_name == "拒绝审批":
        return _service.handle_task_decision(db, request, action="reject", args_text=args_text)
    if command_name == "任务状态":
        return _service.handle_task_decision(db, request, action="status", args_text=args_text)

    return PluginExecutionResult(ok=False, status="unsupported", message=f"未识别的命令: {command_name}")


def execute_scheduled_action(db: Any, request: PluginExecutionRequest) -> PluginExecutionResult:
    """执行定时兜底轮询动作，把遗漏的 rCodex 任务进度同步回原群。"""

    if request.action == "poll_tasks":
        return _service.poll_active_tasks(db, request)
    return execute_action(request)


def execute_webhook_action(db: Any, request: PluginExecutionRequest) -> PluginExecutionResult:
    """接收 rCodex TaskBot 实时出站 Webhook 回调，验签后立即推送方案或交付结果到原群。"""

    return _service.handle_webhook_event(db, request)

"""群聊 / 个人年终总结、月度总结插件。

统计和页面由 vendored 的 ``engine/annual_report`` 生成；本文件只负责：
读取当前群聊记录、调用租户配置的 OpenAI-compatible 模型、把单文件 HTML
存成可分享文件并返回平台标准回复。所有数字由引擎确定性计算，模型只写文案。
"""

from __future__ import annotations

import hashlib
import html as html_lib
import importlib.util
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.core.time import now_shanghai
from app.models.entities import Chatroom, ChatroomMember, Conversation
from app.services.outbound_files import store_outbound_upload
from app.services.plugin_runtime.contracts import (
    PluginExecutionContext,
    PluginExecutionRequest,
    PluginExecutionResult,
)
from app.services.plugin_runtime.messages import PluginMessageAccessError, PluginMessageReader
from app.services.plugin_runtime.rate_limit import PluginRateLimiter
from app.services.plugin_runtime.replies import link_reply, standard_replies, text_reply
from app.services.plugin_runtime.state_store import PluginStateStore
from app.services.plugin_runtime.text_generation import (
    PluginTextGenerationClient,
    PluginTextGenerationError,
)
from app.services.web_screenshots import ScreenshotRequest, capture_screenshot


def _load_engine():
    """按插件目录加载 vendored 包，避免依赖顶层 ``plugins`` 包名。"""

    package_dir = Path(__file__).resolve().with_name("engine") / "annual_report"
    module_name = "annual_report_engine"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        module_name,
        package_dir / "__init__.py",
        submodule_search_locations=[str(package_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError("年终总结引擎不可用")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


_engine = _load_engine()
generate_report = _engine.generate_report

PLUGIN_CODE = "annual_report"
DEFAULT_COMMANDS = (
    "年终总结",
    "年度总结",
    "我的年终总结",
    "我的年度总结",
    "月度总结",
    "我的月度总结",
)
COMMAND_PREFIXES = ("/", "#", "／")
CACHE_NAMESPACE = "annual_report"
CACHE_VERSION = "v1"
MIN_SUBJECT_MESSAGES = 5
USER_RATE_LIMIT = 1
USER_RATE_WINDOW_SECONDS = 600
GROUP_RATE_LIMIT = 1
GROUP_RATE_WINDOW_SECONDS = 120
TITLE_PATTERN = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class AnnualReportConfig:
    """保存当前租户的模型、报告和缓存设置。"""

    use_platform_ai: bool
    llm_api_base: str
    llm_api_key: str
    llm_model: str
    llm_api_protocol: str
    llm_timeout_seconds: int
    temperature: float
    max_tokens: int
    bot_name: str
    workers: int
    sample_limit_per_month: int
    min_messages: int
    max_messages_per_month: int
    cache_hours: int
    ttl_days: int
    send_cover_image: bool
    year_override: int


@dataclass(frozen=True)
class LlmCredentials:
    """一次报告生成使用的模型快照；密钥不会写入日志或状态。"""

    api_base: str
    model: str
    api_key: str
    protocol: str
    timeout_seconds: int
    temperature: float
    max_tokens: int
    source: str


@dataclass(frozen=True)
class ReportRequest:
    """描述一次报告请求的视角与时段。"""

    personal: bool
    monthly: bool
    year: int
    month: int
    period: str
    start: date
    end: date


def matches_event(context) -> dict[str, object]:
    """只匹配群聊文本中的总结命令，私聊和其他消息不进入运行时。"""

    chat_type = str(getattr(context, "chat_type", "") or "").strip().lower()
    message_type = str(getattr(context, "message_type", "") or "text").strip().lower()
    command_name, _args = _parse_command(str(getattr(context, "content", "") or ""))
    matched = chat_type == "group" and message_type == "text" and command_name in DEFAULT_COMMANDS
    return {
        "matched": matched,
        "reason": "annual_report_command_hit" if matched else "annual_report_group_command_required",
        "debug": {"command_name": command_name, "chat_type": chat_type, "message_type": message_type},
    }


def execute_action(request: PluginExecutionRequest) -> PluginExecutionResult:
    """提供重载状态；真正的报告生成需要平台注入的可信群聊会话。"""

    config = _load_config(request.config)
    if request.action == "reload":
        return PluginExecutionResult(
            ok=True,
            status="running",
            message="年终总结插件已就绪。",
            output={
                "use_platform_ai": config.use_platform_ai,
                "llm_configured": bool(config.llm_api_base and config.llm_model),
                "commands": list(DEFAULT_COMMANDS),
            },
        )
    return PluginExecutionResult(
        ok=False,
        status="unsupported",
        message="年终总结需要通过群聊消息触发。",
    )


def execute_message_action(db: Session, request: PluginExecutionRequest) -> PluginExecutionResult:
    """读取群聊记录、生成 HTML 报告并返回文字和链接回复。"""

    if request.action != "execute":
        return execute_action(request)

    context = request.context
    if not _is_trusted_group_text(context):
        return _business_error("group_text_only", "年终总结只支持群聊文本消息。")

    config = _load_config(request.config)

    command_name, argument = _resolve_request_command(request.payload)
    if command_name not in DEFAULT_COMMANDS:
        return _business_error("command_required", "请使用「年终总结」或「我的年度总结」命令。")

    try:
        report_request = _resolve_report_request(command_name, argument, config, now_shanghai())
    except ValueError as exc:
        return _business_error("invalid_period", str(exc))

    target_key = ""
    if report_request.personal:
        target_key = str(context.sender_id or "").strip()
        if not target_key:
            return _business_error("sender_required", "无法识别你的成员身份，请稍后重试。")

    state = PluginStateStore(db, context)
    cache_key = _cache_key(context, report_request, target_key)
    cached = state.get(CACHE_NAMESPACE, cache_key) if config.cache_hours > 0 else None
    if isinstance(cached, Mapping) and str(cached.get("url") or "").strip():
        return _cached_result(cached, report_request)

    credentials, llm_error = _resolve_llm(db, config)
    if llm_error is not None:
        return llm_error

    decision = _consume_rate_limit(db, context)
    if decision is not None:
        return decision

    try:
        rows, room_name = _read_messages(db, context, report_request, config)
    except PluginMessageAccessError:
        return _business_error("access_denied", "当前群聊无法读取消息记录，请检查机器人和群聊绑定。")

    if len(rows) < config.min_messages:
        return PluginExecutionResult(
            ok=True,
            status="completed",
            message=f"{report_request.period}消息不足，未生成总结。",
            output={
                "provider_status": "insufficient_messages",
                "message_count": len(rows),
                "min_messages": config.min_messages,
                "replies": standard_replies(
                    [text_reply(
                        f"{report_request.period}只有 {len(rows)} 条文字消息，"
                        f"至少需要 {config.min_messages} 条才能生成报告。"
                    )]
                ),
            },
        )

    subject_name = ""
    subject_key = ""
    if report_request.personal:
        subject_key = target_key
        subject_name = _subject_name(rows, subject_key)
        subject_rows = sum(1 for row in rows if row["user_key"] == subject_key)
        if subject_rows < MIN_SUBJECT_MESSAGES:
            return _business_error(
                "subject_messages_insufficient",
                f"你在{report_request.period}只有 {subject_rows} 条发言，暂时生成不了个人报告。",
            )
    else:
        subject_key = ""

    call_llm = _build_llm_caller(credentials, context)
    try:
        report_html = generate_report(
            rows,
            call_llm,
            room=room_name,
            yearly=not report_request.monthly,
            year=report_request.year,
            month=report_request.month if report_request.monthly else None,
            target_user_key=subject_key,
            subject_name=subject_name,
            bot_name=config.bot_name,
            sample_limit_per_period=config.sample_limit_per_month,
            workers=config.workers,
            ttl_days=config.ttl_days or None,
        )
    except PluginTextGenerationError:
        return _business_error("llm_failed", "模型服务暂时不可用，请检查模型配置后重试。")
    except ValueError as exc:
        return _business_error("generation_failed", str(exc) or "没有足够的消息生成报告。")
    except Exception as exc:  # noqa: BLE001 - 引擎异常要给用户可读结果
        return _business_error("generation_failed", f"报告生成失败：{type(exc).__name__}")

    url_result = _publish_report(report_html, context, report_request)
    if isinstance(url_result, PluginExecutionResult):
        return url_result
    report_url, file_name = url_result

    title = _report_title(report_html)
    summary_text = _summary_text(rows, report_request, subject_key)
    description = _link_description(report_request, rows, subject_key)

    replies: list[dict[str, Any]] = []
    if config.send_cover_image:
        cover = _cover_image(report_html)
        if cover is not None:
            replies.append(cover)
    replies.append(text_reply(summary_text))
    replies.append(link_reply(url=report_url, title=title, description=description))

    if config.cache_hours > 0:
        state.put(
            CACHE_NAMESPACE,
            cache_key,
            {
                "url": report_url,
                "title": title,
                "summary": summary_text,
                "description": description,
                "created_at": now_shanghai().isoformat(),
            },
            ttl_seconds=config.cache_hours * 3600,
        )

    return PluginExecutionResult(
        ok=True,
        status="completed",
        message=f"已生成{report_request.period}报告。",
        output={
            "provider_status": "completed",
            "report_url": report_url,
            "file_name": file_name,
            "llm_source": credentials.source,
            "message_count": len(rows),
            "member_count": len({row["user_key"] for row in rows}),
            "personal": report_request.personal,
            "period": report_request.period,
            "cached": False,
            "replies": standard_replies(replies, max_count=3),
        },
    )


# ---------------------------------------------------------------- 命令与时段


def _resolve_request_command(payload: Mapping[str, Any]) -> tuple[str, str]:
    """从消息正文读取命令，兼容平台直接给出的 command_name。"""

    content = str(payload.get("content") or "").strip()
    command_name, argument = _parse_command(content)
    explicit = _normalize_command(payload.get("command_name"))
    # 正文里的「我的年终总结」不能被平台归一化后的「年终总结」覆盖，
    # 否则个人报告会被误判成群报告。
    if command_name not in DEFAULT_COMMANDS and explicit in DEFAULT_COMMANDS:
        command_name = explicit
        argument = str(payload.get("command_args") or argument or "").strip()
    return command_name, argument


def _parse_command(content: str) -> tuple[str, str]:
    """解析无前缀、斜杠或全角斜杠命令，返回命令和可选时间参数。"""

    normalized = str(content or "").strip()
    # 微信里常见「@机器人 年终总结」，先去掉开头的 @ 提及再解析命令。
    while normalized.startswith("@"):
        parts = normalized.split(maxsplit=1)
        if len(parts) < 2:
            return "", ""
        normalized = parts[1].lstrip()
    for prefix in COMMAND_PREFIXES:
        if normalized.startswith(prefix):
            normalized = normalized[len(prefix):].lstrip()
            break
    if not normalized:
        return "", ""
    parts = normalized.split(maxsplit=1)
    command = _normalize_command(parts[0])
    argument = parts[1].strip() if len(parts) == 2 else ""
    return command, argument


def _normalize_command(value: Any) -> str:
    normalized = str(value or "").strip()
    for prefix in COMMAND_PREFIXES:
        if normalized.startswith(prefix):
            normalized = normalized[len(prefix):].strip()
            break
    return normalized


def _resolve_report_request(
    command: str,
    argument: str,
    config: AnnualReportConfig,
    now: datetime,
) -> ReportRequest:
    """根据命令和时间参数确定报告视角、年份与月份。"""

    personal = command.startswith("我的") or "个人" in command
    monthly = "月度" in command
    current = now.date()
    year = config.year_override or (current.year - 1 if current.month <= 2 else current.year)
    month = 0
    normalized_argument = str(argument or "").strip()

    if monthly:
        if normalized_argument:
            matched = re.fullmatch(r"(\d{4})-(\d{1,2})", normalized_argument)
            if matched:
                year, month = int(matched.group(1)), int(matched.group(2))
            elif re.fullmatch(r"\d{1,2}", normalized_argument):
                month = int(normalized_argument)
            else:
                raise ValueError("月份格式不对，请使用「月度总结 2026-11」。")
            if not 1 <= month <= 12:
                raise ValueError("月份必须在 1 到 12 之间。")
        else:
            previous_month_last_day = current.replace(day=1) - timedelta(days=1)
            year, month = previous_month_last_day.year, previous_month_last_day.month
        start = date(year, month, 1)
        end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        return ReportRequest(
            personal=personal,
            monthly=True,
            year=year,
            month=month,
            period=f"{year} 年 {month} 月",
            start=start,
            end=end,
        )

    if normalized_argument:
        if not re.fullmatch(r"\d{4}", normalized_argument):
            raise ValueError("年份格式不对，请使用「年终总结 2025」。")
        year = int(normalized_argument)
    if not 2000 <= year <= 2100:
        raise ValueError("报告年份不在支持范围内。")
    return ReportRequest(
        personal=personal,
        monthly=False,
        year=year,
        month=0,
        period=f"{year} 年",
        start=date(year, 1, 1),
        end=date(year + 1, 1, 1),
    )


# ---------------------------------------------------------------- 消息读取


def _read_messages(
    db: Session,
    context: PluginExecutionContext,
    request: ReportRequest,
    config: AnnualReportConfig,
) -> tuple[list[dict[str, Any]], str]:
    """按月读取当前群聊文字消息，过滤机器人自身发言和总结命令。"""

    reader = PluginMessageReader(db, context)
    member_names = _load_member_names(db, context)
    fallback_names: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    room_name = "聊天群"
    month_cursor = request.start.replace(day=1)
    while month_cursor < request.end:
        next_month = (
            month_cursor.replace(year=month_cursor.year + 1, month=1)
            if month_cursor.month == 12
            else month_cursor.replace(month=month_cursor.month + 1)
        )
        start_at = datetime.combine(max(month_cursor, request.start), datetime.min.time())
        end_at = datetime.combine(min(next_month, request.end), datetime.min.time())
        batch = reader.read(
            start_at=start_at,
            end_at=end_at,
            limit=config.max_messages_per_month,
            include_quotes=True,
        )
        if str(batch.conversation_title or "").strip():
            room_name = str(batch.conversation_title).strip()
        for record in batch.messages:
            if record.message_id in seen:
                continue
            if str(record.direction or "").strip().lower() == "out":
                continue
            if _normalize_command(record.content) in DEFAULT_COMMANDS:
                continue
            seen.add(record.message_id)
            user_key = str(record.sender_id or record.sender_name or "").strip()
            text = str(record.content or "").strip()
            if not user_key or not text:
                continue
            raw_name = str(record.sender_name or "").strip()
            if raw_name and raw_name != user_key and not _looks_like_wxid(raw_name):
                fallback_names.setdefault(user_key, raw_name)
            rows.append({
                "sent_at": record.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                "user_key": user_key,
                "name": "",
                "text": text,
            })
        month_cursor = next_month
    for row in rows:
        row["name"] = _display_name(row["user_key"], member_names, fallback_names)
    rows.sort(key=lambda row: row["sent_at"])
    return rows, room_name


def _load_member_names(db: Session, context: PluginExecutionContext) -> dict[str, str]:
    """从当前群成员表读取昵称，作为消息 sender_name 为空时的首选名称。"""

    conversation = db.get(Conversation, int(context.conversation_id or 0))
    if conversation is None:
        return {}
    chatroom = db.scalar(
        select(Chatroom).where(
            Chatroom.channel_id == int(context.channel_id or 0),
            Chatroom.external_id == str(conversation.external_id or ""),
        )
    )
    if chatroom is None:
        return {}
    members = db.scalars(
        select(ChatroomMember).where(
            ChatroomMember.chatroom_id == chatroom.id,
            ChatroomMember.status != "left",
        )
    ).all()
    names: dict[str, str] = {}
    for member in members:
        name = str(member.display_name or member.nickname or "").strip()
        # 部分通道在没拿到昵称时会把 wxid 直接写进 nickname，不能当昵称使用。
        if name and not _looks_like_wxid(name):
            names[str(member.member_external_id)] = name
    return names


def _display_name(
    user_key: str,
    member_names: Mapping[str, str],
    fallback_names: Mapping[str, str],
) -> str:
    """优先群昵称，其次消息自带昵称；都缺失时不再暴露原始 wxid。"""

    name = str(member_names.get(user_key) or fallback_names.get(user_key) or "").strip()
    if name and not _looks_like_wxid(name):
        return name
    if _looks_like_wxid(user_key):
        suffix = re.sub(r"[^0-9A-Za-z]", "", user_key)[-4:]
        return f"成员{suffix}" if suffix else "成员"
    return user_key or "成员"


def _looks_like_wxid(value: str) -> bool:
    normalized = str(value or "").strip()
    if normalized.lower().startswith("wxid_"):
        return True
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{12,}", normalized))


def _subject_name(rows: list[dict[str, Any]], subject_key: str) -> str:
    for row in rows:
        if row["user_key"] == subject_key:
            return str(row["name"] or "")
    return "你"


# ---------------------------------------------------------------- 模型与分享


def _resolve_llm(
    db: Session,
    config: AnnualReportConfig,
) -> tuple[LlmCredentials | None, PluginExecutionResult | None]:
    """优先使用平台 AI 设置，其次使用插件自己的模型配置。"""

    if config.use_platform_ai:
        try:
            from app.services import ai_dispatch

            setting = ai_dispatch.get_ai_setting(db)
            if ai_dispatch.is_ai_ready(setting):
                snapshot = ai_dispatch.snapshot_setting(setting)
                return LlmCredentials(
                    api_base=snapshot.api_base,
                    model=snapshot.model,
                    api_key=snapshot.api_key,
                    protocol="chat_completions",
                    timeout_seconds=config.llm_timeout_seconds,
                    temperature=config.temperature,
                    max_tokens=config.max_tokens,
                    source="platform",
                ), None
        except Exception:  # noqa: BLE001 - 平台 AI 读取失败时退回插件配置
            pass
    if config.llm_api_base and config.llm_model:
        return LlmCredentials(
            api_base=config.llm_api_base,
            model=config.llm_model,
            api_key=config.llm_api_key,
            protocol=config.llm_api_protocol,
            timeout_seconds=config.llm_timeout_seconds,
            temperature=config.temperature,
            max_tokens=config.max_tokens,
            source="plugin",
        ), None
    if config.use_platform_ai:
        return None, _business_error(
            "llm_not_configured",
            "平台 AI 未启用或未配置，请先在平台「AI 设置」里启用对话模型，或在插件设置里填写模型配置。",
        )
    return None, _business_error(
        "llm_not_configured",
        "请先在插件设置中配置模型 API 地址和模型名称。",
    )


def _build_llm_caller(credentials: LlmCredentials, context: PluginExecutionContext):
    """把平台文本生成客户端包装成引擎需要的三元回调。"""

    client = PluginTextGenerationClient(
        api_base=credentials.api_base,
        model=credentials.model,
        api_key=credentials.api_key,
    )

    def call(system_prompt: str, user_content: str, max_tokens: int | None = None) -> str:
        for attempt in range(2):
            try:
                generated = client.generate(
                    user_prompt=user_content,
                    system_prompt=system_prompt,
                    user_id=f"tenant-{context.tenant_id}:binding-{context.binding_id}",
                    timeout_seconds=credentials.timeout_seconds,
                    temperature=credentials.temperature,
                    max_tokens=min(int(max_tokens or credentials.max_tokens), credentials.max_tokens),
                    api_protocol=credentials.protocol,
                )
                return generated.text
            except PluginTextGenerationError as exc:
                message = str(exc)
                # 4xx 多为配置或协议错误，重试没有意义；网络抖动和 5xx 再试一次。
                retryable = attempt == 0 and not any(
                    marker in message for marker in ("HTTP 400", "HTTP 401", "HTTP 403", "HTTP 404", "HTTP 422")
                )
                if not retryable:
                    raise
                time.sleep(1.0)
        raise PluginTextGenerationError("文本生成服务暂时不可用")

    return call


def _publish_report(
    report_html: str,
    context: PluginExecutionContext,
    request: ReportRequest,
) -> tuple[str, str] | PluginExecutionResult:
    """把报告存成租户出站文件，返回可公网访问的地址。"""

    base = str(settings.public_base_url or "").strip().rstrip("/")
    if not base:
        return _business_error("public_base_url_required", "平台尚未配置公共访问地址，暂时无法分享报告。")
    if int(context.channel_id or 0) <= 0:
        return _business_error("channel_required", "当前会话缺少渠道信息，暂时无法分享报告。")
    prefix = "月度总结" if request.monthly else "年度总结"
    file_name = f"{prefix}-{request.period.replace(' ', '')}.html"
    try:
        stored = store_outbound_upload(
            tenant_id=int(context.tenant_id),
            channel_id=int(context.channel_id),
            file_name=file_name,
            content=report_html.encode("utf-8"),
            content_type="text/html; charset=utf-8",
            message_type="file",
        )
    except Exception:  # noqa: BLE001 - 存储失败要返回可读提示
        return _business_error("report_store_failed", "报告保存失败，请稍后重试。")
    # 使用内联路由让微信内置浏览器直接翻页；outbound-files 路由是附件下载，
    # 在手机端会把 HTML 当成文件下载而不是打开报告。
    url = f"{base}/annual-reports/{int(context.channel_id)}/{stored['share_id']}/{quote(stored['file_name'])}"
    return url, str(stored["file_name"])


def _cover_image(report_html: str) -> dict[str, Any] | None:
    """尽力截取报告封面；截图服务不可用时不影响链接发送。"""

    if len(report_html.encode("utf-8")) > 1024 * 1024:
        return None
    try:
        result = capture_screenshot(
            ScreenshotRequest(
                html=report_html,
                width=900,
                height=1600,
                full_page=False,
                format="png",
                wait_ms=500,
                timeout_seconds=60,
            )
        )
    except Exception:  # noqa: BLE001 - 封面只是增强项，失败不影响报告链接
        return None
    return result.as_image_reply()


# ---------------------------------------------------------------- 文案与缓存


def _report_title(report_html: str) -> str:
    matched = TITLE_PATTERN.search(report_html)
    if not matched:
        return "年度总结"
    title = html_lib.unescape(matched.group(1)).strip()
    return title[:200] or "年度总结"


def _summary_text(rows: list[dict[str, Any]], request: ReportRequest, subject_key: str) -> str:
    """生成文字摘要；所有数字来自同一批原始消息。"""

    days = len({row["sent_at"][:10] for row in rows})
    members = len({row["user_key"] for row in rows})
    if subject_key:
        subject_rows = [row for row in rows if row["user_key"] == subject_key]
        counts = Counter(row["user_key"] for row in rows)
        rank = sorted(counts.values(), reverse=True).index(len(subject_rows)) + 1
        return (
            f"你的{request.period}报告已生成。\n"
            f"发言 {len(subject_rows):,} 条，群内第 {rank} 位，活跃 {days} 天。\n"
            "点击下方卡片翻阅完整报告。"
        )
    peak_day, peak_count = _peak_day(rows)
    info = f"文字 {len(rows):,} 条 · {days} 天有发言 · {members} 位成员"
    if peak_day:
        info += f"\n最热闹的一天：{peak_day}（{peak_count} 条）"
    return f"{request.period}报告已生成。\n{info}\n点击下方卡片翻阅完整报告。"


def _link_description(request: ReportRequest, rows: list[dict[str, Any]], subject_key: str) -> str:
    if subject_key:
        return f"{request.period} · 个人报告 · 共 {len(rows):,} 条群聊记录"
    return f"{request.period} · 共 {len(rows):,} 条发言 · 点击翻阅"


def _peak_day(rows: list[dict[str, Any]]) -> tuple[str, int]:
    counts = Counter(row["sent_at"][:10] for row in rows)
    if not counts:
        return "", 0
    day, count = counts.most_common(1)[0]
    return day, count


def _cache_key(
    context: PluginExecutionContext,
    request: ReportRequest,
    target_key: str,
) -> str:
    target = hashlib.sha1(target_key.encode("utf-8")).hexdigest()[:12] if target_key else "group"
    span = "month" if request.monthly else "year"
    return (
        f"{CACHE_VERSION}:{int(context.conversation_id or 0)}:{target}:{span}:"
        f"{request.year}:{request.month}"
    )


def _cached_result(cached: Mapping[str, Any], request: ReportRequest) -> PluginExecutionResult:
    url = str(cached.get("url") or "").strip()
    title = str(cached.get("title") or "").strip() or "年度总结"
    summary = str(cached.get("summary") or "").strip() or f"{request.period}报告已生成。"
    description = str(cached.get("description") or "").strip()
    return PluginExecutionResult(
        ok=True,
        status="completed",
        message=f"已返回缓存好的{request.period}报告。",
        output={
            "provider_status": "cached",
            "report_url": url,
            "personal": request.personal,
            "period": request.period,
            "cached": True,
            "replies": standard_replies(
                [text_reply(summary), link_reply(url=url, title=title, description=description)],
                max_count=2,
            ),
        },
    )


def _consume_rate_limit(db: Session, context: PluginExecutionContext) -> PluginExecutionResult | None:
    """按群和用户做轻量限流，避免重复生成消耗模型额度。"""

    try:
        limiter = PluginRateLimiter(db, context)
        group_decision = limiter.consume(
            "group",
            identity=context.conversation_id,
            limit=GROUP_RATE_LIMIT,
            window_seconds=GROUP_RATE_WINDOW_SECONDS,
        )
        if not group_decision.allowed:
            return _business_error(
                "rate_limited",
                f"本群刚刚生成过报告，请 {max(1, group_decision.retry_after_seconds // 60)} 分钟后再试。",
            )
        user_decision = limiter.consume(
            "user",
            identity=context.sender_id or "anonymous",
            limit=USER_RATE_LIMIT,
            window_seconds=USER_RATE_WINDOW_SECONDS,
        )
        if not user_decision.allowed:
            return _business_error(
                "rate_limited",
                f"生成太频繁，请 {max(1, user_decision.retry_after_seconds // 60)} 分钟后再试。",
            )
    except Exception:  # noqa: BLE001 - 限流服务异常不应阻断正常生成
        return None
    return None


# ---------------------------------------------------------------- 配置与结果


def _is_trusted_group_text(context: PluginExecutionContext | None) -> bool:
    return (
        context is not None
        and int(context.conversation_id or 0) > 0
        and str(context.chat_type or "").strip().lower() == "group"
        and str(context.message_type or "text").strip().lower() == "text"
    )


def _load_config(raw_config: Mapping[str, Any]) -> AnnualReportConfig:
    raw = dict(raw_config or {})
    protocol = str(raw.get("llm_api_protocol") or "chat_completions").strip().lower()
    if protocol not in {"chat_completions", "responses"}:
        protocol = "chat_completions"
    return AnnualReportConfig(
        use_platform_ai=_as_bool(raw.get("use_platform_ai"), default=True),
        llm_api_base=str(raw.get("llm_api_base") or "").strip().rstrip("/"),
        llm_api_key=str(raw.get("llm_api_key") or "").strip(),
        llm_model=str(raw.get("llm_model") or "").strip(),
        llm_api_protocol=protocol,
        llm_timeout_seconds=_bounded_int(raw.get("llm_timeout_seconds"), 90, 30, 180),
        temperature=_bounded_float(raw.get("temperature"), 0.7, 0.0, 2.0),
        max_tokens=_bounded_int(raw.get("max_tokens"), 4000, 400, 8000),
        bot_name=str(raw.get("bot_name") or "小助手").strip() or "小助手",
        workers=_bounded_int(raw.get("workers"), 4, 1, 8),
        sample_limit_per_month=_bounded_int(raw.get("sample_limit_per_month"), 400, 0, 5000),
        min_messages=_bounded_int(raw.get("min_messages"), 100, 10, 5000),
        max_messages_per_month=_bounded_int(raw.get("max_messages_per_month"), 20000, 1000, 20000),
        cache_hours=_bounded_int(raw.get("cache_hours"), 24, 0, 168),
        ttl_days=_bounded_int(raw.get("ttl_days"), 0, 0, 365),
        send_cover_image=_as_bool(raw.get("send_cover_image"), default=False),
        year_override=_bounded_int(raw.get("year_override"), 0, 0, 2100),
    )


def _bounded_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        normalized = default
    return max(minimum, min(normalized, maximum))


def _bounded_float(value: Any, default: float, minimum: float, maximum: float) -> float:
    try:
        normalized = float(value)
    except (TypeError, ValueError):
        normalized = default
    return max(minimum, min(normalized, maximum))


def _as_bool(value: Any, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value or "").strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


def _business_error(provider_status: str, message: str) -> PluginExecutionResult:
    """返回可读错误，不暴露模型凭据或内部路径。"""

    return PluginExecutionResult(
        ok=False,
        status="error",
        message=message,
        output={
            "provider_status": provider_status,
            "replies": standard_replies([text_reply(message)]),
        },
    )

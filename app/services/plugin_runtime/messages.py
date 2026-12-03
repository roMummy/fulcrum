from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.tenant_context import require_tenant_id
from app.core.time import ensure_shanghai_datetime
from app.models.entities import BotPlugin, Conversation, Message
from app.services.message_view import REFER_LABELS, parse_quote_payload
from app.services.plugin_runtime.contracts import PluginExecutionContext


# 群总结按配置可读取一天几千条消息；共享读取层必须与插件配置的最大值一致。
MAX_PLUGIN_MESSAGE_LIMIT = 20000


class PluginMessageAccessError(ValueError):
    """插件消息查询缺少可信定位信息，或目标资源不属于当前执行上下文。"""


@dataclass(frozen=True)
class PluginMessageRecord:
    """传给插件的最小消息记录，不暴露 ORM 对象和渠道原始载荷。"""

    message_id: int
    created_at: datetime
    direction: str
    sender_id: str | None
    sender_name: str
    content: str
    formatted_text: str
    message_type: str = "text"
    quoted_sender: str | None = None
    quoted_content: str | None = None


@dataclass(frozen=True)
class PluginMessageBatch:
    """一次受控消息读取的会话信息与按时间排序结果。"""

    conversation_id: int
    conversation_title: str
    channel_type: str
    start_at: datetime
    end_at: datetime
    messages: tuple[PluginMessageRecord, ...]

    @property
    def total(self) -> int:
        return len(self.messages)


class PluginMessageReader:
    """依据平台可信执行上下文读取当前租户的群聊文本消息。"""

    def __init__(self, db: Session, context: PluginExecutionContext):
        self.db = db
        self.context = context

    def read(
        self,
        *,
        start_at: datetime,
        end_at: datetime,
        limit: int,
        include_quotes: bool = False,
    ) -> PluginMessageBatch:
        """校验完整归属后读取时间范围内最近的文本/引用消息，并按时间正序返回。"""

        tenant_id = require_tenant_id()
        if int(self.context.tenant_id) != tenant_id:
            raise PluginMessageAccessError("插件执行租户与当前租户会话不一致")
        normalized_start = ensure_shanghai_datetime(start_at)
        normalized_end = ensure_shanghai_datetime(end_at)
        if normalized_end <= normalized_start:
            raise PluginMessageAccessError("消息查询时间范围不合法")
        normalized_limit = _normalize_limit(limit)

        binding = self.db.get(BotPlugin, int(self.context.binding_id))
        if binding is None:
            raise PluginMessageAccessError("插件绑定不存在或不属于当前租户")
        if int(binding.bot_id) != int(self.context.bot_id):
            raise PluginMessageAccessError("插件绑定与执行机器人不一致")

        conversation_id = _require_positive_id(self.context.conversation_id, "插件执行上下文缺少目标会话")
        conversation = self.db.get(Conversation, conversation_id)
        if conversation is None:
            raise PluginMessageAccessError("目标会话不存在或不属于当前租户")
        if int(conversation.bot_id) != int(binding.bot_id):
            raise PluginMessageAccessError("目标会话不属于当前插件机器人")
        if self.context.channel_id is not None and int(conversation.channel_id or 0) != int(self.context.channel_id):
            raise PluginMessageAccessError("目标会话不属于当前插件渠道")
        if str(conversation.chat_type or "").strip().lower() != "group":
            raise PluginMessageAccessError("消息总结只允许读取群聊会话")

        allowed_types = ("text", "quote") if include_quotes else ("text",)
        # 先按时间倒序限制数据库返回量，再在内存中恢复正序。这样大型群聊只读取
        # 指定窗口内最近的有限消息，同时使用主键作为同秒消息的稳定排序依据。
        rows = self.db.scalars(
            select(Message)
            .where(
                Message.conversation_id == conversation_id,
                Message.created_at >= normalized_start,
                Message.created_at < normalized_end,
                Message.message_type.in_(allowed_types),
                func.trim(Message.content) != "",
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(normalized_limit)
        ).all()
        records = tuple(_to_record(row) for row in reversed(rows))
        return PluginMessageBatch(
            conversation_id=conversation_id,
            conversation_title=str(conversation.title or conversation.external_id or "群聊").strip() or "群聊",
            channel_type=str(conversation.channel_type or self.context.channel_type or "").strip(),
            start_at=normalized_start,
            end_at=normalized_end,
            messages=records,
        )


def _extract_quote_metadata(message: Message) -> dict[str, Any] | None:
    """从引用消息正文或原始请求快照提取被引用发送者与原文，避免向插件泄漏原始 XML。"""

    parsed = parse_quote_payload(message.content)
    if parsed:
        return parsed
    raw = str(getattr(message, "raw_request_json", None) or "").strip()
    if not raw:
        return None
    try:
        snapshot = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(snapshot, dict):
        return None
    details = snapshot.get("details") if isinstance(snapshot.get("details"), dict) else {}
    quote = details.get("quote_payload") or snapshot.get("quote")
    if isinstance(quote, dict):
        return quote
    return parse_quote_payload(snapshot.get("content_xml"))


def _format_quote_ref(quote: dict[str, Any]) -> tuple[str | None, str | None]:
    """整理被引用消息的发送者名称与展示文本，非文本引用退化为标准媒体标签。"""

    quoted_sender = re.sub(r"\s+", " ", str(quote.get("ref_name") or quote.get("sender_name") or "")).strip() or None
    ref_type = int(quote.get("ref_type") or 0) if str(quote.get("ref_type") or "").isdigit() else 0
    raw_ref = re.sub(r"\s+", " ", str(quote.get("ref_content") or quote.get("content") or "")).strip()
    if ref_type in REFER_LABELS:
        quoted_content = REFER_LABELS[ref_type]
    elif raw_ref.startswith("<"):
        quoted_content = "[引用消息]"
    else:
        quoted_content = raw_ref or None
    return quoted_sender, quoted_content


def _to_record(message: Message) -> PluginMessageRecord:
    """把数据库消息压缩为业务插件可使用的稳定文本结构。"""

    message_type = str(message.message_type or "text").strip().lower() or "text"
    content = re.sub(r"\s+", " ", str(message.content or "")).strip()
    sender_name = str(message.sender_name or message.sender_id or "").strip()
    if not sender_name:
        sender_name = "机器人" if str(message.direction or "").strip().lower() == "out" else "成员"

    quoted_sender: str | None = None
    quoted_content: str | None = None
    if message_type == "quote":
        quote = _extract_quote_metadata(message)
        if quote:
            title = re.sub(r"\s+", " ", str(quote.get("title") or "")).strip()
            if title:
                content = title
            quoted_sender, quoted_content = _format_quote_ref(quote)

    if quoted_content:
        quote_prefix = f"{quoted_sender}: " if quoted_sender else ""
        formatted_text = f"{sender_name}: {content} [引用 {quote_prefix}{quoted_content}]"
    else:
        formatted_text = f"{sender_name}: {content}"

    return PluginMessageRecord(
        message_id=int(message.id),
        created_at=ensure_shanghai_datetime(message.created_at),
        direction=str(message.direction or "").strip(),
        sender_id=str(message.sender_id).strip() if message.sender_id else None,
        sender_name=sender_name,
        content=content,
        formatted_text=formatted_text,
        message_type=message_type,
        quoted_sender=quoted_sender,
        quoted_content=quoted_content,
    )


def _normalize_limit(limit: int) -> int:
    """拒绝模糊或过大的查询量，避免插件意外扫描整个会话历史。"""

    if isinstance(limit, bool):
        raise PluginMessageAccessError("消息查询数量必须是正整数")
    try:
        normalized = int(limit)
    except (TypeError, ValueError) as exc:
        raise PluginMessageAccessError("消息查询数量必须是正整数") from exc
    if normalized <= 0:
        raise PluginMessageAccessError("消息查询数量必须是正整数")
    if normalized > MAX_PLUGIN_MESSAGE_LIMIT:
        raise PluginMessageAccessError(f"单次最多读取 {MAX_PLUGIN_MESSAGE_LIMIT} 条消息")
    return normalized


def _require_positive_id(value: int | None, message: str) -> int:
    """可信上下文中的资源编号仍需做类型和正数校验。"""

    if isinstance(value, bool):
        raise PluginMessageAccessError(message)
    try:
        normalized = int(value) if value is not None else 0
    except (TypeError, ValueError) as exc:
        raise PluginMessageAccessError(message) from exc
    if normalized <= 0:
        raise PluginMessageAccessError(message)
    return normalized


from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from app.core.logging import get_logger
from app.core.settings import settings
from app.models.entities import Channel, Conversation, TaskJob
from app.services.outbound_files import externalize_media_payload
from app.services.task_queue import enqueue_job
from app.services.plugin_scopes import plugin_group_conversation_enabled
from app.services.workwechat_cloud_poll import notify_cloud_job_enqueued, resolve_outbound_job_type


logger = get_logger(__name__)


def enqueue_outbound_job(
    db: Session,
    *,
    conversation: Conversation,
    channel: Channel,
    payload: dict[str, Any],
    plugin_code: str,
    related_type: str,
    related_id: int | None,
    priority: int,
    available_at: datetime | None = None,
    dedupe_key: str | None = None,
    max_attempts: int = 3,
) -> TaskJob:
    """通过统一渠道路由创建一个出站任务。

    插件只描述标准消息和业务归属，不感知企微云轮询、云端直发或其他渠道的
    队列差异。计划发送、幂等键和重试次数也在这里统一传入底层任务队列。
    """

    if not plugin_group_conversation_enabled(db, channel=channel, conversation=conversation, plugin_code=plugin_code):
        raise ValueError("当前群未启用该插件，已停止创建推送任务")

    outbound_payload = dict(payload)
    if str(channel.channel_type or "").strip() == "wechat_webridge":
        # 微桥手机端只接收可下载的媒体地址，不能把 base64 塞进任务队列；在入队边界统一落盘转 URL。
        outbound_payload = externalize_media_payload(
            outbound_payload,
            tenant_id=int(channel.tenant_id),
            channel_id=int(channel.id),
            public_base_url=str(settings.public_base_url or ""),
            provenance={"origin": "sent", "conversation_id": int(conversation.id)},
        )
        if any(str(key).lower().endswith("base64") and value for key, value in outbound_payload.items()):
            raise ValueError("微桥主动推送媒体需要先配置 PUBLIC_BASE_URL")

    job = enqueue_job(
        db,
        job_type=resolve_outbound_job_type(channel),
        payload={
            "channel_id": channel.id,
            "conversation_id": conversation.id,
            "payload": outbound_payload,
            "plugin_code": plugin_code,
        },
        priority=priority,
        related_type=related_type,
        related_id=related_id,
        available_at=available_at,
        dedupe_key=dedupe_key,
        max_attempts=max_attempts,
    )
    # 云轮询通知只是实时唤醒信号，非企微或非云轮询渠道会直接返回空结果；
    # 插件无需根据 provider 类型编写分支。
    notify_cloud_job_enqueued(channel, job)
    return job


def enqueue_outbound_jobs(
    db: Session,
    *,
    conversation: Conversation,
    channel: Channel,
    payloads: Iterable[dict[str, Any]],
    plugin_code: str,
    related_type: str,
    related_id: int | None,
    priority: int,
) -> list[int]:
    if not plugin_group_conversation_enabled(db, channel=channel, conversation=conversation, plugin_code=plugin_code):
        return []
    job_ids: list[int] = []
    for payload in payloads:
        job = enqueue_outbound_job(
            db,
            conversation=conversation,
            channel=channel,
            payload=payload,
            plugin_code=plugin_code,
            priority=priority,
            related_type=related_type,
            related_id=related_id,
        )
        job_ids.append(job.id)
    return job_ids


def enqueue_outbound_jobs_by_conversation(
    db: Session,
    *,
    conversations: Iterable[Conversation],
    plugin_code: str,
    related_type: str,
    related_id: int | None,
    priority: int,
    payload_builder: Callable[[Conversation, Channel], list[dict[str, Any]]],
    log_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    job_ids: list[int] = []
    failed_targets: list[dict[str, Any]] = []
    pushed_conversation_ids: list[int] = []
    skipped_conversation_ids: list[int] = []
    pushed_conversation_count = 0
    skipped_conversation_count = 0

    for conversation in conversations:
        try:
            channel = db.get(Channel, int(conversation.channel_id or 0))
            if channel is None:
                raise ValueError("channel_not_found")
            if not channel.is_enabled:
                raise ValueError("channel_disabled")

            # 群未授权是正常跳过，不能进入异常回滚而撤销其他群已创建的任务。
            if not plugin_group_conversation_enabled(db, channel=channel, conversation=conversation, plugin_code=plugin_code):
                skipped_conversation_count += 1
                skipped_conversation_ids.append(int(conversation.id))
                continue

            payloads = payload_builder(conversation, channel)
            job_ids.extend(
                enqueue_outbound_jobs(
                    db,
                    conversation=conversation,
                    channel=channel,
                    payloads=payloads,
                    plugin_code=plugin_code,
                    related_type=related_type,
                    related_id=related_id,
                    priority=priority,
                )
            )
            pushed_conversation_count += 1
            pushed_conversation_ids.append(int(conversation.id))
        except Exception as exc:
            failed_target = {
                "conversation_id": conversation.id,
                "channel_id": int(conversation.channel_id or 0),
                "external_id": str(conversation.external_id or "").strip(),
                "error": str(exc),
            }
            failed_targets.append(failed_target)
            logger.warning(
                "outbound batch skipped failed conversation",
                extra={
                    "plugin_code": plugin_code,
                    **(log_context or {}),
                    **failed_target,
                },
            )
            db.rollback()

    return {
        "job_ids": job_ids,
        "failed_targets": failed_targets,
        "pushed_conversation_ids": pushed_conversation_ids,
        "skipped_conversation_ids": skipped_conversation_ids,
        "pushed_conversation_count": pushed_conversation_count,
        "skipped_conversation_count": skipped_conversation_count,
    }


def enqueue_proactive_push_batch(
    db: Session,
    *,
    conversations: Iterable[Conversation],
    plugin_code: str,
    related_type: str,
    related_id: int | None,
    priority: int,
    payload_builder: Callable[[Conversation, Channel], list[dict[str, Any]]],
    log_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return enqueue_outbound_jobs_by_conversation(
        db,
        conversations=conversations,
        plugin_code=plugin_code,
        related_type=related_type,
        related_id=related_id,
        priority=priority,
        payload_builder=payload_builder,
        log_context=log_context,
    )

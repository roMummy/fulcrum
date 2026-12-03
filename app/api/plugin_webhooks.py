"""平台级通用插件入站 Webhook 分发接口。

不耦合任何特定第三方服务，仅负责按 binding_id 定位启用中的插件绑定、执行请求体上限
与限流防护、恢复租户上下文与绑定密钥，并交由插件自身的 `execute_webhook_action` 验签处理。
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.core.db import SessionLocal, TenantSessionLocal
from app.core.logging import get_logger
from app.core.tenant_context import tenant_scope
from app.core.tenant_db import platform_session, tenant_session
from app.models.entities import BotPlugin
from app.services.plugin_runtime.service import execute_binding_webhook_action


logger = get_logger(__name__)
router = APIRouter(prefix="/api/plugins/webhooks", tags=["plugin-webhooks"])

MAX_PLUGIN_WEBHOOK_BODY_BYTES = 512 * 1024
RATE_LIMIT_MAX_REQUESTS = 120
RATE_LIMIT_WINDOW_SECONDS = 60.0
MAX_RATE_LIMIT_BUCKETS = 4096
FILTERED_HEADER_NAMES = frozenset({"cookie", "host", "connection", "content-length"})

_rate_lock = threading.Lock()
_rate_buckets: dict[int, deque[float]] = {}


def _allow_binding_webhook(binding_id: int) -> bool:
    """按 binding_id 做有界滑窗限流，防止外部异常重试或恶意洪水打垮应用进程。"""

    now = time.monotonic()
    cutoff = now - RATE_LIMIT_WINDOW_SECONDS
    with _rate_lock:
        if binding_id not in _rate_buckets and len(_rate_buckets) >= MAX_RATE_LIMIT_BUCKETS:
            # 淘汰最旧桶，保证内存占用严格有界。
            oldest_key = next(iter(_rate_buckets))
            _rate_buckets.pop(oldest_key, None)
        bucket = _rate_buckets.setdefault(binding_id, deque())
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if len(bucket) >= RATE_LIMIT_MAX_REQUESTS:
            return False
        bucket.append(now)
        return True


def reset_plugin_webhook_rate_limits() -> None:
    """供测试清理内存限流状态。"""

    with _rate_lock:
        _rate_buckets.clear()


async def _read_bounded_body(request: Request) -> bytes:
    """按上限流式读取原始请求体，先拦 Content-Length 再校验真实字节数。"""

    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_PLUGIN_WEBHOOK_BODY_BYTES:
        raise HTTPException(status_code=413, detail="webhook_payload_too_large")

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > MAX_PLUGIN_WEBHOOK_BODY_BYTES:
            raise HTTPException(status_code=413, detail="webhook_payload_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


def _extract_safe_headers(request: Request) -> dict[str, str]:
    """透传小写请求头供插件验签，剥离 Cookie/Host 等无关或敏感传输头。"""

    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        lowered = key.lower().strip()
        if not lowered or lowered in FILTERED_HEADER_NAMES:
            continue
        headers[lowered] = value
    return headers


def _map_result_http_status(ok: bool, status: str) -> int:
    normalized = str(status or "").strip().lower()
    if normalized == "unauthorized":
        return 401
    if normalized == "forbidden":
        return 403
    if normalized in {"unsupported", "not_found"}:
        return 404
    if normalized in {"invalid_input", "bad_request"}:
        return 400
    if normalized == "rate_limited":
        return 429
    if ok:
        return 200
    return 422


async def _dispatch_plugin_webhook(binding_id: int, action: str, request: Request) -> JSONResponse:
    if binding_id <= 0:
        raise HTTPException(status_code=404, detail="plugin_binding_not_found")
    if not _allow_binding_webhook(binding_id):
        raise HTTPException(status_code=429, detail="plugin_webhook_rate_limited")

    raw_bytes = await _read_bounded_body(request)
    raw_body = raw_bytes.decode("utf-8", errors="replace")
    parsed_json: Any = None
    if raw_body.strip():
        try:
            parsed_json = json.loads(raw_body)
        except ValueError:
            parsed_json = None

    payload = {
        "raw_body": raw_body,
        "json_body": parsed_json,
        "headers": _extract_safe_headers(request),
        "query_params": dict(request.query_params),
        "method": request.method.upper(),
    }

    # 先通过平台会话定位绑定所属租户，再切换至严格租户隔离会话执行插件验签与业务动作。
    with platform_session(SessionLocal) as auth_db:
        binding_meta = auth_db.get(BotPlugin, binding_id)
        if binding_meta is None or binding_meta.status == "unbound":
            raise HTTPException(status_code=404, detail="plugin_binding_not_found")
        if binding_meta.status != "enabled":
            raise HTTPException(status_code=403, detail="plugin_binding_disabled")
        tenant_id = int(binding_meta.tenant_id)
        resolved_binding_id = int(binding_meta.id)

    def _execute_in_tenant_session() -> tuple[int, dict[str, Any]]:
        # 在独立线程池中执行同步数据库操作与插件回调（如 Kitesurf 截图渲染），避免阻塞 ASGI 事件循环。
        with tenant_scope(tenant_id), tenant_session(TenantSessionLocal) as db:
            binding = db.get(BotPlugin, resolved_binding_id)
            if binding is None or binding.status != "enabled":
                raise HTTPException(status_code=404, detail="plugin_binding_not_found")
            result = execute_binding_webhook_action(db, binding, action=action, payload=payload)
            if result is None:
                db.rollback()
                raise HTTPException(status_code=404, detail="plugin_webhook_unsupported")
            http_status = _map_result_http_status(result.ok, result.status)
            if result.ok:
                db.commit()
            else:
                db.rollback()
            return http_status, {
                "ok": bool(result.ok),
                "status": result.status,
                "message": result.message,
            }

    http_status, response_body = await run_in_threadpool(_execute_in_tenant_session)
    return JSONResponse(status_code=http_status, content=response_body)


@router.post("/{binding_id}")
async def receive_plugin_webhook(binding_id: int, request: Request) -> JSONResponse:
    """接收外部系统对指定插件绑定的默认 Webhook 回调。"""

    return await _dispatch_plugin_webhook(binding_id, "webhook", request)


@router.post("/{binding_id}/{action}")
async def receive_plugin_webhook_action(binding_id: int, action: str, request: Request) -> JSONResponse:
    """接收外部系统对指定插件绑定的命名 Webhook 动作回调。"""

    cleaned_action = str(action or "").strip()[:64] or "webhook"
    return await _dispatch_plugin_webhook(binding_id, cleaned_action, request)

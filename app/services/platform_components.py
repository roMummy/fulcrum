"""平台级 Kitesurf/Hindsight 组件状态和健康检查。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings import settings
from app.core.time import now_shanghai
from app.models.saas import PlatformComponent

COMPONENTS = {
    "kitesurf": {"name": "Kitesurf 截图服务", "description": "为群总结、Markdown 和网页截图提供统一渲染。"},
    "hindsight": {"name": "Hindsight 长期记忆", "description": "为 AI 对话提供平台统一的长期记忆召回与写入。"},
}


@dataclass(frozen=True)
class ComponentView:
    code: str
    name: str
    description: str
    is_enabled: bool
    configured: bool
    health_status: str
    last_checked_at: datetime | None
    last_result_summary: str


def ensure_components(db: Session) -> None:
    """幂等创建固定组件记录，避免页面访问时修改数据库事务。"""

    existing = {item.code for item in db.scalars(select(PlatformComponent)).all()}
    for code in COMPONENTS:
        if code not in existing:
            db.add(PlatformComponent(code=code, is_enabled=True, health_status="unknown"))
    db.flush()


def configured(code: str) -> bool:
    if code == "kitesurf":
        return bool(str(settings.kitesurf_ws_url or "").strip())
    if code == "hindsight":
        return bool(str(settings.hindsight_url or "").strip())
    return False


def list_component_views(db: Session) -> list[ComponentView]:
    ensure_components(db)
    rows = {item.code: item for item in db.scalars(select(PlatformComponent)).all()}
    return [
        ComponentView(
            code=code,
            name=meta["name"],
            description=meta["description"],
            is_enabled=rows[code].is_enabled,
            configured=configured(code),
            health_status=rows[code].health_status,
            last_checked_at=rows[code].last_checked_at,
            last_result_summary=str(rows[code].last_result_summary or ""),
        )
        for code, meta in COMPONENTS.items()
    ]


def set_component_enabled(db: Session, code: str, enabled: bool) -> PlatformComponent:
    if code not in COMPONENTS:
        raise ValueError("组件不存在")
    ensure_components(db)
    item = db.scalar(select(PlatformComponent).where(PlatformComponent.code == code))
    if item is None:
        raise ValueError("组件状态不可用")
    if enabled and not configured(code):
        raise ValueError("组件尚未配置，不能启用")
    item.is_enabled = bool(enabled)
    if not enabled:
        item.health_status = "unknown"
        item.last_result_summary = "已停用"
    db.flush()
    return item


def is_component_enabled(code: str) -> bool:
    """运行时快速读取组件开关；异常时按未停用处理，避免阻断主业务。"""

    from app.core.db import SessionLocal

    try:
        with SessionLocal() as db:
            item = db.scalar(select(PlatformComponent).where(PlatformComponent.code == code))
            return item is None or bool(item.is_enabled)
    except Exception:
        return True


def check_component(db: Session, code: str) -> PlatformComponent:
    """执行轻量健康检查，不保存内部地址、密钥或供应商原始响应。"""

    if code not in COMPONENTS:
        raise ValueError("组件不存在")
    ensure_components(db)
    item = db.scalar(select(PlatformComponent).where(PlatformComponent.code == code))
    if item is None:
        raise ValueError("组件状态不可用")
    if not configured(code):
        item.health_status = "unconfigured"
        item.last_result_summary = "尚未配置平台服务地址"
    elif code == "kitesurf":
        item.health_status = "healthy"
        item.last_result_summary = "已配置 Kitesurf WebSocket 服务"
    else:
        try:
            with urllib.request.urlopen(str(settings.hindsight_url).rstrip("/") + "/health", timeout=5) as response:
                body = json.loads(response.read() or b"{}")
            healthy = response.status == 200 and str(body.get("status") or "").lower() in {"healthy", "ok"}
            item.health_status = "healthy" if healthy else "unhealthy"
            item.last_result_summary = "服务健康" if healthy else "服务返回非健康状态"
        except (OSError, ValueError, urllib.error.URLError):
            item.health_status = "unhealthy"
            item.last_result_summary = "无法连接 Hindsight 服务"
    item.last_checked_at = now_shanghai()
    db.flush()
    return item

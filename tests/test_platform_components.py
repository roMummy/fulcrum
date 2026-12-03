from __future__ import annotations

from datetime import datetime

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.db import Base
from app.models.saas import PlatformComponent
from app.services import platform_components


def _session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[PlatformComponent.__table__])
    return sessionmaker(bind=engine)()


def test_component_records_are_initialized_and_can_be_disabled(monkeypatch):
    db = _session()
    monkeypatch.setattr(platform_components, "configured", lambda code: True)

    views = platform_components.list_component_views(db)
    assert [item.code for item in views] == ["kitesurf", "hindsight"]
    assert all(item.is_enabled for item in views)

    item = platform_components.set_component_enabled(db, "kitesurf", False)
    db.commit()
    assert item.is_enabled is False
    assert platform_components.list_component_views(db)[0].last_result_summary == "已停用"


def test_component_enable_requires_platform_configuration(monkeypatch):
    db = _session()
    monkeypatch.setattr(platform_components, "configured", lambda code: False)
    platform_components.ensure_components(db)
    item = db.query(PlatformComponent).filter_by(code="hindsight").one()

    try:
        platform_components.set_component_enabled(db, "hindsight", True)
    except ValueError as exc:
        assert "尚未配置" in str(exc)
    else:
        raise AssertionError("未配置组件不应启用")
    assert item.is_enabled is True


def test_kitesurf_health_check_records_safe_summary(monkeypatch):
    db = _session()
    monkeypatch.setattr(platform_components, "configured", lambda code: code == "kitesurf")
    item = platform_components.check_component(db, "kitesurf")
    assert item.health_status == "healthy"
    assert item.last_result_summary == "已配置 Kitesurf WebSocket 服务"
    assert isinstance(item.last_checked_at, datetime)

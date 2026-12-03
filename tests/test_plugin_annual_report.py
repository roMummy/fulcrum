from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENGINE_PACKAGE = PROJECT_ROOT / "plugins" / "annual_report" / "engine" / "annual_report"


def _load_engine():
    """直接加载插件内 vendored 引擎，避免测试依赖插件运行时初始化。"""

    module_name = "annual_report_engine_test"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        module_name,
        ENGINE_PACKAGE / "__init__.py",
        submodule_search_locations=[str(ENGINE_PACKAGE)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _sample_messages() -> list[dict[str, str]]:
    names = {"u0": "阿梨", "u1": "阿博", "u2": "小陈"}
    texts = ["今晚打本吗", "这装备不错", "周五聚餐", "新赛季开了", "哈哈哈"]
    rows = []
    start = datetime(2026, 1, 1, 20, 0)
    for index in range(120):
        user_key = f"u{index % 3}"
        sent_at = start + timedelta(days=index * 3, minutes=index % 50)
        rows.append({
            "sent_at": sent_at.strftime("%Y-%m-%d %H:%M:%S"),
            "user_key": user_key,
            "name": names[user_key],
            "text": texts[index % len(texts)],
        })
    return rows


def test_vendored_engine_generates_group_year_report_without_ai() -> None:
    engine = _load_engine()
    html = engine.generate_report(
        _sample_messages(),
        None,
        room="测试群",
        yearly=True,
        year=2026,
    )

    assert "<title>" in html
    assert "2026 年" in html
    assert len(html.encode("utf-8")) > 10_000


def test_vendored_engine_generates_personal_report_without_ai() -> None:
    engine = _load_engine()
    html = engine.generate_report(
        _sample_messages(),
        None,
        room="测试群",
        yearly=True,
        year=2026,
        target_user_key="u0",
        subject_name="阿梨",
    )

    assert "阿梨" in html
    assert "2026 年" in html


def test_vendored_engine_generates_monthly_report_without_ai() -> None:
    engine = _load_engine()
    html = engine.generate_report(
        _sample_messages(),
        None,
        room="测试群",
        yearly=False,
        year=2026,
        month=1,
    )

    assert "2026 年 1 月" in html

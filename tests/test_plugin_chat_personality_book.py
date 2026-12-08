from __future__ import annotations

import html as html_lib
import importlib.util
import json
import shutil
import sys
from datetime import date, datetime, timedelta
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.db import Base
from app.core.tenant_context import tenant_scope
from app.core.tenant_db import platform_session, tenant_session
from app.core.time import SHANGHAI_TZ
from app.models.entities import Bot, BotPlugin, Channel, Conversation, Message, Plugin
from app.models.saas import Tenant
from app.services.plugin_runtime.contracts import (
    PluginExecutionContext,
    PluginExecutionRequest,
    PluginExecutionResult,
)
from app.models.entities import TaskJob

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = PROJECT_ROOT / "plugins" / "chat_personality_book"
ENGINE_PACKAGE = PLUGIN_ROOT / "engine" / "chat_personality_book"


def _load_engine():
    module_name = "chat_personality_book_test_engine"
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


def _load_plugin():
    module_name = "chat_personality_book_plugin_test"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        module_name,
        PLUGIN_ROOT / "plugin.py",
        submodule_search_locations=[str(PLUGIN_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


book = _load_engine()
plugin = _load_plugin()


def _directory_context():
    from app.services.plugin_directory import DirectoryPluginContext

    return DirectoryPluginContext(
        plugin_code="chat_personality_book",
        binding_id=1,
        bot_id=1,
        channel_id=1,
        channel_type="telegram",
        chat_type="group",
        message_type="text",
        command_prefix="/",
        content="人格分析",
        sender_id="wxid_target_0001",
        conversation_external_id="fictional-group",
        mentioned_self=False,
    )


@pytest.fixture()
def book_env(tmp_path: Path):
    engine = create_engine(f"sqlite:///{tmp_path / 'chat-personality-book.db'}")
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    fixture = json.loads((PLUGIN_ROOT / "examples" / "chat.json").read_text(encoding="utf-8"))
    base_time = datetime(2026, 11, 1, 0, 0, tzinfo=SHANGHAI_TZ)
    with platform_session(factory) as db:
        tenant = Tenant(code="book", name="虚构租户", status="active")
        plugin_row = Plugin(code="chat_personality_book", display_name="人格分析", plugin_type="command")
        db.add_all([tenant, plugin_row])
        db.flush()
        bot = Bot(tenant_id=tenant.id, name="虚构机器人", status="running", is_enabled=True)
        db.add(bot)
        db.flush()
        channel = Channel(
            tenant_id=tenant.id,
            bot_id=bot.id,
            name="虚构渠道",
            channel_type="telegram",
            status="online",
            is_enabled=True,
        )
        db.add(channel)
        db.flush()
        conversation = Conversation(
            tenant_id=tenant.id,
            bot_id=bot.id,
            channel_id=channel.id,
            channel_type="telegram",
            external_id="fictional-group",
            title="产品设计小组",
            chat_type="group",
        )
        binding = BotPlugin(
            tenant_id=tenant.id,
            bot_id=bot.id,
            plugin_id=plugin_row.id,
            status="enabled",
        )
        db.add_all([conversation, binding])
        db.flush()
        sender_ids = {
            "林一帆": "wxid_target_0001",
            "阿哲": "wxid_friend_0001",
            "小鹿": "wxid_friend_0002",
        }
        message_ids: dict[str, int] = {}
        for number, item in enumerate(fixture["messages"], start=1):
            kind = str(item.get("kind") or "text")
            message_type = "voice" if kind == "audio" else kind
            stamp = None
            if item.get("timestamp"):
                stamp = datetime.fromisoformat(item["timestamp"]).replace(tzinfo=SHANGHAI_TZ)
            row = Message(
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                direction="in",
                sender_id=sender_ids[item["sender"]],
                sender_name=item["sender"],
                content=str(item.get("text") or ""),
                message_type=message_type,
                status="received",
                created_at=stamp or base_time + timedelta(days=20, seconds=number),
            )
            db.add(row)
            db.flush()
            message_ids[item["id"]] = int(row.id)
        db.commit()
        identity = {
            "tenant_id": int(tenant.id),
            "bot_id": int(bot.id),
            "channel_id": int(channel.id),
            "binding_id": int(binding.id),
            "conversation_id": int(conversation.id),
            "target_sender_id": sender_ids["林一帆"],
            "message_ids": message_ids,
        }
    try:
        yield factory, identity
    finally:
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


def _context(identity: dict, **overrides) -> PluginExecutionContext:
    values = {
        "tenant_id": identity["tenant_id"],
        "binding_id": identity["binding_id"],
        "bot_id": identity["bot_id"],
        "channel_id": identity["channel_id"],
        "conversation_id": identity["conversation_id"],
        "sender_id": identity["target_sender_id"],
        "channel_type": "telegram",
        "chat_type": "group",
        "message_type": "text",
    }
    values.update(overrides)
    return PluginExecutionContext(**values)


def _config(**overrides) -> dict:
    values = {
        "use_platform_ai": False,
        "llm_api_base": "https://model.example.test/v1",
        "llm_api_key": "fictional-key",
        "llm_model": "fictional-model",
        "llm_api_protocol": "chat_completions",
        "llm_timeout_seconds": 30,
        "temperature": 0.4,
        "max_tokens": 5000,
        "min_target_messages": 5,
        "max_target_messages": 500,
        "max_context_messages": 20000,
        "max_period_days": 366,
        "max_input_chars": 100000,
    }
    values.update(overrides)
    return values


def _load_plugin_copy(package_dir: Path, module_name: str):
    if not package_dir.exists():
        shutil.copytree(PLUGIN_ROOT, package_dir, ignore=shutil.ignore_patterns("__pycache__"))
    spec = importlib.util.spec_from_file_location(
        module_name,
        package_dir / "plugin.py",
        submodule_search_locations=[str(package_dir)],
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _analysis_with_ids(message_ids: dict[str, int]) -> dict:
    analysis = json.loads((PLUGIN_ROOT / "examples" / "analysis.json").read_text(encoding="utf-8"))

    def mapped(value):
        if isinstance(value, str) and value in message_ids:
            return f"m{message_ids[value]}"
        if isinstance(value, list):
            return [mapped(item) for item in value]
        if isinstance(value, dict):
            return {key: mapped(item) for key, item in value.items()}
        return value

    mapped_analysis = mapped(analysis)
    mapped_analysis["letter"] = mapped_analysis["letter"].replace("一帆：", "多线程拆解玩家：")
    return mapped_analysis


class _Generated:
    def __init__(self, text: str):
        self.text = text
        self.token_usage = 100


def test_example_has_62_messages_51_target_messages_and_14_pages(tmp_path: Path) -> None:
    fixture = json.loads((PLUGIN_ROOT / "examples" / "chat.json").read_text(encoding="utf-8"))
    analysis = json.loads((PLUGIN_ROOT / "examples" / "analysis.json").read_text(encoding="utf-8"))
    prepared = book.prepare(fixture)
    assert len(fixture["messages"]) == 62
    assert prepared["view"]["totals"]["messages"] == 51
    assert prepared["view"]["totals"]["days"] == 13
    assert prepared["view"]["totals"]["media"] == {"图片": 1}
    page = book.render(fixture, analysis)
    assert page.count("{ title:", page.index("const PAGE_DEFS"), page.index("function buildPages")) == 14
    assert "connect-src 'none'" in page
    assert len(page.encode("utf-8")) > 2_000_000
    assert "wx.qlogo.cn" not in page
    embedded = page.split('<script type="application/json" id="data">', 1)[1].split("</script>", 1)[0]
    data = json.loads(embedded)
    for axis in data["result"]["axes"].values():
        for quote in axis["for"] + axis["against"]:
            source = next(item for item in fixture["messages"] if item["id"] == quote["id"])
            assert quote["text"] == source["text"]


def test_renderer_rejects_forged_and_other_speaker_evidence() -> None:
    fixture = json.loads((PLUGIN_ROOT / "examples" / "chat.json").read_text(encoding="utf-8"))
    analysis = json.loads((PLUGIN_ROOT / "examples" / "analysis.json").read_text(encoding="utf-8"))
    forged = json.loads(json.dumps(analysis))
    forged["axes"]["EI"]["for"] = ["m999999"]
    with pytest.raises(ValueError, match="target speaker"):
        book.render(fixture, forged)
    other = json.loads(json.dumps(analysis))
    other["axes"]["EI"]["for"] = ["m1"]
    with pytest.raises(ValueError, match="target speaker"):
        book.render(fixture, other)


def test_command_matcher_is_limited_to_group_text() -> None:
    class Context:
        content = "人格分析 2026-11"
        chat_type = "group"
        message_type = "text"

    matched = plugin.matches_event(Context())
    assert matched["matched"] is True
    Context.chat_type = "direct"
    assert plugin.matches_event(Context())["matched"] is False
    Context.chat_type = "group"
    Context.message_type = "image"
    assert plugin.matches_event(Context())["matched"] is False


def test_telegram_file_reply_degrades_to_text_not_attachment() -> None:
    from app.services.plugin_directory import _build_auto_outbound_payloads

    context = replace(_directory_context(), channel_type="telegram")
    payloads = _build_auto_outbound_payloads(
        context,
        {"replies": [{"type": "file", "file_name": "book.html", "file_url": "https://example.test/book.html"}]},
    )
    assert payloads == [{"message_type": "text", "content": "book.html\nhttps://example.test/book.html"}]


def test_renderer_escapes_script_breakout_and_preserves_exact_quote() -> None:
    fixture = json.loads((PLUGIN_ROOT / "examples" / "chat.json").read_text(encoding="utf-8"))
    analysis = json.loads((PLUGIN_ROOT / "examples" / "analysis.json").read_text(encoding="utf-8"))
    evidence_id = analysis["axes"]["SN"]["for"][0]
    evidence = next(item for item in fixture["messages"] if item["id"] == evidence_id)
    payload = '</script><script>alert("x")</script> __REPORT_THEME__ & <img src=x>'
    evidence["text"] = payload
    page = book.render(fixture, analysis)
    assert payload not in page
    assert "\\u003c/script\\u003e" in page
    embedded = page.split('<script type="application/json" id="data">', 1)[1].split("</script>", 1)[0]
    assert json.loads(embedded)["result"]["axes"]["SN"]["for"][0]["text"] == payload
    assert html_lib.escape(payload) not in page


def test_plugin_end_to_end_counts_image_and_uses_only_stable_target_id(book_env, monkeypatch) -> None:
    factory, identity = book_env
    from app.core.settings import settings
    monkeypatch.setattr(settings, "public_base_url", "https://fulcrum.example.test")
    generated = json.dumps(_analysis_with_ids(identity["message_ids"]), ensure_ascii=False)
    limiter_patch = {
        "allowed": True,
        "retry_after_seconds": 0,
        "limit": 1,
        "remaining": 0,
        "reset_at": datetime(2026, 11, 1, tzinfo=SHANGHAI_TZ),
    }
    decision = type("Decision", (), limiter_patch)()
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db, patch.object(plugin.PluginRateLimiter, "consume", return_value=decision):
        with patch.object(plugin.PluginTextGenerationClient, "generate", return_value=_Generated(generated)):
            result = plugin.execute_message_action(
                db,
                PluginExecutionRequest(
                    action="execute",
                    config=_config(),
                    payload={"content": "人格分析 2026-11", "command_name": "人格分析"},
                    context=_context(identity),
                ),
            )
    assert isinstance(result, PluginExecutionResult)
    assert result.ok, result
    assert result.status == "completed"
    assert result.output["provider_status"] == "completed"
    assert result.output["delivery_status"] == "shared_link"
    assert result.output["target_message_count"] == 51
    assert result.output["context_message_count"] == 62
    assert result.output["page_count"] == 14
    assert result.output["size_bytes"] > 2_000_000
    assert result.output["report_url"].startswith("https://fulcrum.example.test/annual-reports/")
    replies = result.output["replies"]
    assert [item["type"] for item in replies] == ["text", "link"]
    assert len(replies) == 2
    assert "private_notice" not in result.output
    assert replies[1]["url"] == result.output["report_url"]
    assert len(result.output["sha256"]) == 64


def test_same_name_different_stable_id_is_not_included(book_env) -> None:
    factory, identity = book_env
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db:
        db.add(
            Message(
                tenant_id=identity["tenant_id"],
                conversation_id=identity["conversation_id"],
                direction="in",
                sender_id="wxid_same_name_other",
                sender_name="林一帆",
                content="同名但不是我",
                message_type="text",
                status="received",
                created_at=datetime(2026, 11, 7, 12, 0, tzinfo=SHANGHAI_TZ),
            )
        )
        db.commit()
        window = plugin._read_target_messages(
            db,
            _context(identity),
            plugin.BookPeriod(date(2026, 11, 1), date(2026, 11, 30), "2026 年 11 月"),
            plugin._load_config(_config()),
        )
    assert len(window.target_messages) == 51
    assert "同名但不是我" not in {item["text"] for item in window.target_messages}
    others = [item for item in window.context_messages if item["sender"] != "林一帆"]
    assert all(item["sender"].startswith(("member-", "other:")) for item in others)


def test_messages_are_redacted_before_rendering(book_env) -> None:
    factory, identity = book_env
    sensitive = "联系 13812345678 或 demo@example.com，账号 wxid_abcdef123456"
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db:
        target = db.query(Message).filter(
            Message.conversation_id == identity["conversation_id"],
            Message.sender_id == identity["target_sender_id"],
            Message.message_type == "text",
            Message.content != "",
        ).first()
        target.content = sensitive
        db.commit()
        window = plugin._read_target_messages(
            db,
            _context(identity),
            plugin.BookPeriod(date(2026, 11, 1), date(2026, 11, 30), "2026 年 11 月"),
            plugin._load_config(_config()),
        )
    rendered_texts = [item["text"] for item in window.context_messages]
    assert all("13812345678" not in text and "demo@example.com" not in text and "wxid_abcdef123456" not in text for text in rendered_texts)
    assert any("[手机号已脱敏]" in text and "[邮箱已脱敏]" in text and "[账号已脱敏]" in text for text in rendered_texts)
    assert window.prompt_messages


def test_forged_live_model_evidence_fails_without_artifact(book_env) -> None:
    factory, identity = book_env
    analysis = _analysis_with_ids(identity["message_ids"])
    analysis["axes"]["EI"]["for"] = ["m999999"]
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db:
        with patch.object(plugin.PluginTextGenerationClient, "generate", return_value=_Generated(json.dumps(analysis, ensure_ascii=False))):
            result = plugin.execute_message_action(
                db,
                PluginExecutionRequest(action="execute", config=_config(), payload={"content": "人格分析 2026-11"}, context=_context(identity)),
            )
    assert result.ok is False
    assert result.output["provider_status"] == "model_evidence_invalid"
    assert result.output["reason_code"] == "model_evidence_invalid"
    assert not (Path("/tmp") / "book.html").exists()


@pytest.mark.parametrize(
    ("generated", "reason_code"),
    [
        ("not-json", "model_json_invalid"),
        (json.dumps({"mbti": "ENTP"}), "model_schema_invalid"),
        (json.dumps({"mbti": "ENTP", "axes": []}), "model_schema_invalid"),
    ],
)
def test_invalid_model_output_uses_stable_reason_without_link(
    book_env, monkeypatch, generated: str, reason_code: str
) -> None:
    factory, identity = book_env
    from app.core.settings import settings
    monkeypatch.setattr(settings, "public_base_url", "https://fulcrum.example.test")
    decision = type("Decision", (), {"allowed": True, "retry_after_seconds": 0})()
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db, patch.object(
        plugin.PluginRateLimiter, "consume", return_value=decision
    ), patch.object(plugin.PluginTextGenerationClient, "generate", return_value=_Generated(generated)):
        result = plugin.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config=_config(),
                payload={"content": "人格分析 2026-11"},
                context=_context(identity),
            ),
        )
    assert result.ok is False
    assert result.output["provider_status"] == reason_code
    assert result.output["reason_code"] == reason_code
    assert "report_url" not in result.output
    assert all(item.get("type") != "link" for item in result.output.get("replies", []))


def test_prompt_states_text_only_evidence_and_null_when_unsupported() -> None:
    prompt = plugin._analysis_prompt(
        [{"id": "m1", "kind": "text", "timestamp": "2026-11-01 10:00:00", "text": "虚构原话"}],
        plugin.BookPeriod(date(2026, 11, 1), date(2026, 11, 30), "2026 年 11 月"),
    )
    assert "kind=text、text 非空" in prompt
    assert "无依据时使用 null" in prompt
    assert "方向必须与暂定类型一致" in plugin._analysis_system_prompt()


def test_image_target_id_is_rejected_as_evidence(book_env) -> None:
    factory, identity = book_env
    analysis = _analysis_with_ids(identity["message_ids"])
    image_id = identity["message_ids"]["m62a"]
    analysis["axes"]["EI"]["for"] = [f"m{image_id}"]
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db:
        with patch.object(plugin.PluginTextGenerationClient, "generate", return_value=_Generated(json.dumps(analysis, ensure_ascii=False))), patch.object(plugin.logger, "warning") as warning:
            result = plugin.execute_message_action(
                db,
                PluginExecutionRequest(
                    action="execute",
                    config=_config(),
                    payload={"content": "人格分析 2026-11"},
                    context=_context(identity),
                ),
            )
    assert result.ok is False
    assert result.output["provider_status"] == "model_evidence_invalid"
    assert "report_url" not in result.output
    warning.assert_called_once()
    assert warning.call_args.kwargs["extra"] == {
        "tenant_id": identity["tenant_id"],
        "binding_id": identity["binding_id"],
        "reason_code": "model_evidence_invalid",
    }


def test_input_limit_truncates_oldest_text_messages(book_env) -> None:
    factory, identity = book_env
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db:
        target = db.query(Message).filter(
            Message.conversation_id == identity["conversation_id"],
            Message.sender_id == identity["target_sender_id"],
            Message.message_type == "text",
            Message.content != "",
        ).first()
        target.content = "长" * 110_000
        db.commit()
        window = plugin._read_target_messages(
            db,
            _context(identity),
            plugin.BookPeriod(date(2026, 11, 1), date(2026, 11, 30), "2026 年 11 月"),
            plugin._load_config(_config()),
        )
    assert window.original_text_count == 50
    assert len(window.prompt_messages) < 50
    assert all("长" * 1000 not in item["text"] for item in window.prompt_messages)


def test_renderer_failure_leaves_no_artifact(book_env, monkeypatch) -> None:
    factory, identity = book_env
    decision = type("Decision", (), {"allowed": True, "retry_after_seconds": 0})()
    monkeypatch.setattr(plugin, "_generate_analysis", lambda *args, **kwargs: _analysis_with_ids(identity["message_ids"]))
    workdirs: list[Path] = []
    real_mkdtemp = plugin.tempfile.mkdtemp

    def tracking_mkdtemp(*args, **kwargs):
        path = Path(real_mkdtemp(*args, **kwargs))
        workdirs.append(path)
        return str(path)

    monkeypatch.setattr(plugin.tempfile, "mkdtemp", tracking_mkdtemp)
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db, patch.object(
        plugin.PluginRateLimiter, "consume", return_value=decision
    ), patch.object(plugin, "render_book", side_effect=ValueError("broken render")):
        result = plugin.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config=_config(),
                payload={"content": "人格分析 2026-11"},
                context=_context(identity),
            ),
        )
    assert result.output["provider_status"] == "render_failed"
    assert workdirs
    assert all(not path.exists() for path in workdirs)


def test_model_failure_fails_closed(book_env) -> None:
    factory, identity = book_env
    decision = type("Decision", (), {"allowed": True, "retry_after_seconds": 0})()
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db, patch.object(plugin.PluginRateLimiter, "consume", return_value=decision):
        with patch.object(plugin, "_generate_analysis", side_effect=TimeoutError("timed out")):
            result = plugin.execute_message_action(
                db,
                PluginExecutionRequest(action="execute", config=_config(), payload={"content": "人格分析 2026-11"}, context=_context(identity)),
            )
    assert result.ok is False
    assert result.output["provider_status"] == "generation_timeout"


def test_link_delivery_never_creates_private_notice(book_env, monkeypatch) -> None:
    factory, identity = book_env
    from app.core.settings import settings
    monkeypatch.setattr(settings, "public_base_url", "https://fulcrum.example.test")
    generated = json.dumps(_analysis_with_ids(identity["message_ids"]), ensure_ascii=False)
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db:
        with patch.object(plugin.PluginTextGenerationClient, "generate", return_value=_Generated(generated)):
            result = plugin.execute_message_action(
                db,
                PluginExecutionRequest(
                    action="execute",
                    config=_config(),
                    payload={"content": "人格分析 2026-11"},
                    context=_context(identity),
                ),
            )
    assert result.ok is True
    assert result.output["provider_status"] == "completed"
    assert [item["type"] for item in result.output["replies"]] == ["text", "link"]
    from app.services.plugin_directory import _build_auto_outbound_payloads
    payloads = _build_auto_outbound_payloads(_directory_context(), result.output)
    # Telegram's directory adapter converts the standard link card to readable text.
    # The plugin contract remains exactly one text plus one link card; no attachment
    # or private direct-conversation task is created by this plugin.
    assert [item["message_type"] for item in payloads] == ["text", "text"]
    assert result.output["report_url"] in payloads[-1]["content"]
    assert all(item["message_type"] not in {"file", "video"} for item in payloads)
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as audit_db:
        assert audit_db.query(TaskJob).filter(TaskJob.related_type == "personality_book_task").count() == 0
        assert audit_db.query(Conversation).filter(Conversation.chat_type == "direct").count() == 0


def test_manifest_is_default_disabled_and_has_no_private_delivery_flag() -> None:
    import tomllib
    manifest = tomllib.loads((PLUGIN_ROOT / "config.toml").read_text(encoding="utf-8"))
    assert manifest["plugin"]["default_enabled"] is False
    assert "delivery_enabled" not in manifest["runtime"]


def test_engine_cache_key_tracks_content_for_upgrade_and_rollback(tmp_path: Path) -> None:
    old_dir = tmp_path / "old" / "chat_personality_book"
    new_dir = tmp_path / "new" / "chat_personality_book"
    old = _load_plugin_copy(old_dir, "hot_upgrade_old_plugin")
    new = _load_plugin_copy(new_dir, "hot_upgrade_new_plugin")
    assert old._engine.__name__ == new._engine.__name__
    (new_dir / "engine" / "chat_personality_book" / "__init__.py").write_text(
        (new_dir / "engine" / "chat_personality_book" / "__init__.py").read_text(encoding="utf-8")
        + "\n# 0.1.1 test marker\n",
        encoding="utf-8",
    )
    upgraded = _load_plugin_copy(new_dir, "hot_upgrade_upgraded_plugin")
    assert upgraded._engine.__name__ != old._engine.__name__
    (new_dir / "engine" / "chat_personality_book" / "__init__.py").write_text(
        (old_dir / "engine" / "chat_personality_book" / "__init__.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    rollback = _load_plugin_copy(new_dir, "hot_upgrade_rollback_plugin")
    assert rollback._engine.__name__ == old._engine.__name__


def test_default_period_is_current_year_to_date() -> None:
    period = plugin._resolve_period("", 366, date(2026, 12, 8))
    assert period.start == date(2026, 1, 1)
    assert period.end == date(2026, 12, 8)
    assert period.label == "2026 年至今"


def test_text_analysis_keeps_most_recent_messages_when_over_limit(book_env) -> None:
    factory, identity = book_env
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db:
        period = plugin.BookPeriod(date(2026, 11, 1), date(2026, 11, 30), "2026 年 11 月")
        full = plugin._read_target_messages(
            db, _context(identity), period, plugin._load_config(_config(max_target_messages=500))
        )
        truncated = plugin._read_target_messages(
            db, _context(identity), period, plugin._load_config(_config(max_target_messages=20, min_target_messages=5))
        )
    assert truncated.original_text_count == 50
    assert len(truncated.prompt_messages) == 20
    assert all(item["kind"] == "text" for item in truncated.prompt_messages)
    assert [item["id"] for item in truncated.prompt_messages] == [item["id"] for item in full.prompt_messages][-20:]


def test_upgrade_ignores_legacy_fixed_engine_module(tmp_path: Path) -> None:
    legacy = object()
    previous = sys.modules.get("chat_personality_book_engine")
    sys.modules["chat_personality_book_engine"] = legacy
    try:
        package_dir = tmp_path / "new" / "chat_personality_book"
        upgraded = _load_plugin_copy(package_dir, "hot_upgrade_legacy_cache_plugin")
        assert upgraded._engine is not legacy
        assert upgraded._engine.__name__.startswith("chat_personality_book_engine_")
        assert sys.modules["chat_personality_book_engine"] is legacy
    finally:
        if previous is None:
            sys.modules.pop("chat_personality_book_engine", None)
        else:
            sys.modules["chat_personality_book_engine"] = previous

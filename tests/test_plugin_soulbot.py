from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path

from app.core.time import SHANGHAI_TZ

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = PROJECT_ROOT / "plugins" / "soulbot"


def _load_plugin():
    module_name = "soulbot_test_plugin"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, PLUGIN_ROOT / "plugin.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


plugin = _load_plugin()
service = plugin.service


def test_default_config_and_relationship_tiers() -> None:
    config = service.load_config({})
    assert config.enabled is True
    assert config.group_reply_mode == "all"
    assert config.bot_name
    assert service.tier_for(-80)[0] == "死敌"
    assert service.tier_for(0)[0] == "路人"
    assert service.tier_for(95)[0] == "恋人"


def test_mood_decay_moves_towards_baseline() -> None:
    now = datetime(2026, 12, 8, 15, 0, tzinfo=SHANGHAI_TZ)
    mood = service.default_mood(now - timedelta(hours=2))
    mood["energetic"] = 90
    mood["happy"] = -60
    decayed = service.apply_mood_decay(mood, now)
    assert decayed["energetic"] < 90
    assert decayed["happy"] > -60
    assert decayed["last_updated"] > mood["last_updated"]


def test_echo_requires_three_distinct_senders() -> None:
    now = service._ms()
    session: dict = {}
    assert service.record_echo(session, "a", "哈哈哈", now) is None
    assert service.record_echo(session, "a", "哈哈哈", now + 1000) is None
    assert service.record_echo(session, "b", "哈哈哈", now + 2000) is None
    assert service.record_echo(session, "c", "哈哈哈", now + 3000) == "哈哈哈"


def test_cp_detection_finds_repeated_pair() -> None:
    now = service._ms()
    session: dict = {}
    for sender in ["a", "b", "a", "b", "a", "b", "a", "b"]:
        service.record_sender(session, sender, now)
        now += 1000
    pair = service.detect_cp(session)
    assert pair is not None
    assert {pair["a"], pair["b"]} == {"a", "b"}
    assert pair["count"] >= 4


def test_sticker_assets_are_available() -> None:
    stickers = service.load_stickers()
    assert len(stickers) >= 50
    assert all(sticker["file"] for sticker in stickers)


def test_clean_reply_strips_links_and_clamps_length() -> None:
    reply = service.clean_reply("看这个 https://example.com/a 笑死", 20)
    assert "https://" not in reply
    assert len(reply) <= 21


def test_message_execution_replies_when_mentioned(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.core.db import Base
    from app.core.tenant_context import tenant_scope
    from app.core.tenant_db import platform_session, tenant_session
    from app.models.entities import Bot, BotPlugin, Channel, Conversation, Plugin
    from app.models.saas import Tenant
    from app.services.plugin_runtime.contracts import (
        PluginExecutionContext,
        PluginExecutionRequest,
    )

    engine = create_engine(f"sqlite:///{tmp_path / 'soulbot.db'}")
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    with platform_session(factory) as db:
        tenant = Tenant(code="soul", name="Soul", status="active")
        plugin_row = Plugin(code="soulbot", display_name="SoulBot", plugin_type="observer")
        db.add_all([tenant, plugin_row])
        db.flush()
        bot = Bot(tenant_id=tenant.id, name="bot", status="running", is_enabled=True)
        db.add(bot)
        db.flush()
        channel = Channel(
            tenant_id=tenant.id,
            bot_id=bot.id,
            name="channel",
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
            external_id="group-1",
            title="测试群",
            chat_type="group",
        )
        db.add(conversation)
        db.flush()
        binding = BotPlugin(
            tenant_id=tenant.id,
            bot_id=bot.id,
            plugin_id=plugin_row.id,
            status="enabled",
            config_json="{}",
        )
        db.add(binding)
        db.commit()
        identity = {
            "tenant_id": int(tenant.id),
            "bot_id": int(bot.id),
            "channel_id": int(channel.id),
            "conversation_id": int(conversation.id),
            "binding_id": int(binding.id),
        }

    class FakeClient:
        def generate(self, **kwargs):
            assert "在吗" in kwargs["user_prompt"]
            return SimpleNamespace(text="在呢，咋了")

    monkeypatch.setattr(service, "build_llm_client", lambda db, config: FakeClient())
    with tenant_scope(identity["tenant_id"]), tenant_session(factory) as db:
        result = plugin.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config={
                    "enabled": True,
                    "group_reply_mode": "all",
                    "always_reply_to_mention": True,
                    "use_platform_ai": False,
                    "llm_api_base": "https://model.example.test/v1",
                    "llm_api_key": "fictional",
                    "llm_model": "fictional",
                    "sticker_chance": 0,
                    "dismiss_with_sticker_chance": 0,
                    "admin_sender_ids": ["wxid_admin"],
                },
                payload={"content": "@bot 在吗", "mentioned_self": True, "command_name": ""},
                context=PluginExecutionContext(
                    tenant_id=identity["tenant_id"],
                    binding_id=identity["binding_id"],
                    bot_id=identity["bot_id"],
                    channel_id=identity["channel_id"],
                    conversation_id=identity["conversation_id"],
                    sender_id="wxid_admin",
                    channel_type="telegram",
                    chat_type="group",
                    message_type="text",
                ),
            ),
        )
    assert result.ok is True
    assert result.status == "completed"
    assert result.output["replies"][0]["content"] == "在呢，咋了"

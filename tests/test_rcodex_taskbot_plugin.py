"""rCodex TaskBots 纯插件端到端单元测试（引用读取、需求池、汇总派发、定时回发与确认闭环）。"""

from __future__ import annotations

import base64
import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker


PROJECT_ROOT = Path(__file__).resolve().parents[1]
TEST_RUNTIME = PROJECT_ROOT / ".run" / "test-runtime" / "rcodex-taskbot"

os.environ["APP_ENV"] = "test"
os.environ["DATA_DIR"] = str(TEST_RUNTIME / "data")
os.environ["DATABASE_URL"] = f"sqlite:///{TEST_RUNTIME / 'app.db'}"
os.environ["LOG_DIR"] = str(TEST_RUNTIME / "logs")
os.environ["AUTH_SEED_DEMO_USERS"] = "false"

from app.core.db import Base
from app.core.settings import settings
from app.core.tenant_context import tenant_scope
from app.core.tenant_db import platform_session, tenant_session
from app.core.time import now_shanghai
from app.models.entities import Bot, BotPlugin, Channel, Conversation, Message, Plugin, TaskJob
from app.models.saas import Tenant
from app.services.plugin_directory import get_discovered_plugin, load_directory_plugin
from app.services.plugin_runtime.contracts import PluginExecutionContext, PluginExecutionRequest
from app.services.plugin_runtime.http_client import PluginHttpResponse
from app.services.plugin_runtime.messages import PluginMessageReader


class FakeHttpClient:
    """拦截插件对 rCodex Hook 的全部 HTTP 调用，模拟两阶段任务流转。"""

    def __init__(self):
        self.calls: list[dict[str, Any]] = []
        self.task_state: dict[str, Any] = {
            "id": "tb_demo_001",
            "title": "群需求与 Bug 汇总",
            "status": "analyzing",
            "planMarkdown": "## 优先级\n- P0: 修复刷新掉登录\n- P1: 支持 CSV 导出",
            "resultMarkdown": "## 交付摘要\n已完成 P0 修复并通过单元测试。",
            "gitBranch": "taskbot/rcodex-dev/tb_demo_001",
            "changedFiles": ["services/gateway/src/auth.ts"],
        }

    def request(self, method: str, url: str, *, headers=None, json_body=None, **kwargs):
        self.calls.append({"method": method, "url": url, "headers": dict(headers or {}), "json_body": json_body})
        if method == "POST" and url.endswith("/tasks"):
            return PluginHttpResponse(
                status_code=202,
                headers={"content-type": "application/json"},
                body=json.dumps({"ok": True, "idempotent": False, "task": self.task_state}).encode("utf-8"),
                url=url,
            )
        if method == "GET" and "/tasks/" in url:
            return PluginHttpResponse(
                status_code=200,
                headers={"content-type": "application/json"},
                body=json.dumps({"ok": True, "task": self.task_state}).encode("utf-8"),
                url=url,
            )
        if method == "POST" and url.endswith("/confirm"):
            self.task_state["status"] = "queued_execute"
            return PluginHttpResponse(
                status_code=202,
                headers={"content-type": "application/json"},
                body=json.dumps({"ok": True, "task": self.task_state}).encode("utf-8"),
                url=url,
            )
        if method == "POST" and "/approvals/" in url:
            self.task_state["status"] = "executing"
            self.task_state.pop("pendingApproval", None)
            return PluginHttpResponse(
                status_code=200,
                headers={"content-type": "application/json"},
                body=json.dumps({"ok": True, "resolved": True, "task": self.task_state}).encode("utf-8"),
                url=url,
            )
        return PluginHttpResponse(
            status_code=200,
            headers={"content-type": "application/json"},
            body=json.dumps({"ok": True, "task": self.task_state}).encode("utf-8"),
            url=url,
        )


@pytest.fixture()
def rcodex_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        settings,
        "plugin_secret_key",
        base64.urlsafe_b64encode(b"r" * 32).decode("ascii"),
    )
    engine = create_engine(f"sqlite:///{tmp_path / 'rcodex-taskbot.db'}")
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    now = now_shanghai()

    with platform_session(factory) as db:
        tenant = Tenant(code="devteam", name="研发团队", status="active")
        plugin = Plugin(code="rcodex_taskbot", display_name="rCodex 任务小助手", plugin_type="command")
        db.add_all([tenant, plugin])
        db.flush()

        bot = Bot(tenant_id=tenant.id, name="研发群助手", status="running", is_enabled=True)
        db.add(bot)
        db.flush()

        channel = Channel(
            tenant_id=tenant.id,
            bot_id=bot.id,
            name="企微研发群渠道",
            channel_type="wechat_webridge",
            status="online",
            is_enabled=True,
        )
        db.add(channel)
        db.flush()

        binding = BotPlugin(
            tenant_id=tenant.id,
            bot_id=bot.id,
            plugin_id=plugin.id,
        )
        db.add(binding)
        db.flush()

        conversation = Conversation(
            tenant_id=tenant.id,
            bot_id=bot.id,
            channel_id=channel.id,
            channel_type="wechat_webridge",
            chat_type="group",
            external_id="wx_group_dev@chatroom",
            title="rCodex 核心研发群",
        )
        db.add(conversation)
        db.flush()

        quote_xml = (
            "<msg><appmsg><title>这个登录超时我昨天也复现了</title><type>57</type>"
            "<refermsg><type>1</type><displayname>测试同学</displayname>"
            "<content>刷新页面后偶尔被踢回登录页</content></refermsg></appmsg></msg>"
        )
        db.add_all([
            Message(
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                direction="in",
                message_type="text",
                sender_id="member_1",
                sender_name="测试同学",
                content="刷新页面后偶尔被踢回登录页",
                status="received",
                created_at=now - timedelta(minutes=20),
            ),
            Message(
                tenant_id=tenant.id,
                conversation_id=conversation.id,
                direction="in",
                message_type="quote",
                sender_id="member_2",
                sender_name="后端同学",
                content=quote_xml,
                status="received",
                created_at=now - timedelta(minutes=10),
            ),
        ])
        db.commit()
        return {
            "factory": factory,
            "tenant_id": tenant.id,
            "bot_id": bot.id,
            "channel_id": channel.id,
            "binding_id": binding.id,
            "conversation_id": conversation.id,
        }


def test_plugin_discovery_and_reload():
    discovered = get_discovered_plugin("rcodex_taskbot", force=True)
    assert discovered is not None
    assert discovered.is_valid, discovered.errors
    loaded = load_directory_plugin("rcodex_taskbot", force=True)
    assert loaded.instance is not None

    result = loaded.instance.execute_action(
        PluginExecutionRequest(action="reload", config={"rcodex_base_url": "http://127.0.0.1:8787", "hook_token": "tbk_123"})
    )
    assert result.ok is True
    assert result.output.get("configured") is True


def test_plugin_message_reader_supports_quote_messages_when_enabled(rcodex_env):
    now = now_shanghai()
    context = PluginExecutionContext(
        tenant_id=rcodex_env["tenant_id"],
        binding_id=rcodex_env["binding_id"],
        bot_id=rcodex_env["bot_id"],
        channel_id=rcodex_env["channel_id"],
        conversation_id=rcodex_env["conversation_id"],
        channel_type="wechat_webridge",
        chat_type="group",
    )
    with tenant_scope(rcodex_env["tenant_id"]), tenant_session(rcodex_env["factory"]) as db:
        reader = PluginMessageReader(db, context)
        text_only = reader.read(start_at=now - timedelta(hours=1), end_at=now + timedelta(minutes=1), limit=50)
        assert text_only.total == 1

        with_quotes = reader.read(
            start_at=now - timedelta(hours=1),
            end_at=now + timedelta(minutes=1),
            limit=50,
            include_quotes=True,
        )
        assert with_quotes.total == 2
        quote_record = with_quotes.messages[1]
        assert quote_record.message_type == "quote"
        assert quote_record.quoted_sender == "测试同学"
        assert "刷新页面后偶尔被踢回登录页" in (quote_record.quoted_content or "")
        assert "[引用 测试同学: 刷新页面后偶尔被踢回登录页]" in quote_record.formatted_text


def test_rcodex_taskbot_end_to_end_group_workflow(rcodex_env, monkeypatch):
    from plugins.rcodex_taskbot import plugin as plugin_mod

    service_mod = plugin_mod._service
    client_mod = service_mod._client_module

    # 验证多小助手 Token 映射解析
    multi_secret = "rcodex-dev=tbk_dev_secret\nfulcrum-ops=tbk_ops_secret"
    assert client_mod.resolve_hook_token(multi_secret, "rcodex-dev") == "tbk_dev_secret"
    assert client_mod.resolve_hook_token(multi_secret, "fulcrum-ops") == "tbk_ops_secret"
    assert client_mod.resolve_hook_token("tbk_single", "any-bot") == "tbk_single"

    fake_http = FakeHttpClient()
    monkeypatch.setattr(client_mod, "PluginHttpClient", lambda: fake_http)

    base_config = {
        "rcodex_base_url": "https://rcodex.example.test",
        "hook_token": multi_secret,
        "bot_id": "rcodex-dev",
        "admin_sender_ids": ["admin_wx_1"],
        "history_hours": 24,
        "max_history_messages": 100,
        "auto_poll_enabled": True,
        "render_as_image": False,
    }

    def make_context(sender_id: str, message_id: int) -> PluginExecutionContext:
        return PluginExecutionContext(
            tenant_id=rcodex_env["tenant_id"],
            binding_id=rcodex_env["binding_id"],
            bot_id=rcodex_env["bot_id"],
            channel_id=rcodex_env["channel_id"],
            conversation_id=rcodex_env["conversation_id"],
            message_id=message_id,
            sender_id=sender_id,
            channel_type="wechat_webridge",
            chat_type="group",
            message_type="quote",
        )

    with tenant_scope(rcodex_env["tenant_id"]), tenant_session(rcodex_env["factory"]) as db:
        # 1. 非管理员尝试记需求被拦截
        denied = plugin_mod.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config=base_config,
                payload={"command_name": "记需求", "command_args": "加个暗黑模式"},
                context=make_context("normal_user", 100),
            ),
        )
        assert denied.status == "forbidden"

        # 2. 管理员引用群消息「记bug」
        quoted_payload = {
            "command_name": "记bug",
            "command_args": "高频复现，优先查",
            "normalized_event": {
                "sender": {"name": "技术负责人"},
                "details": {
                    "quote_payload": {
                        "title": "记bug 高频复现，优先查",
                        "ref_type": 1,
                        "ref_name": "测试同学",
                        "ref_content": "刷新页面后偶尔被踢回登录页",
                    }
                },
            },
        }
        collected = plugin_mod.execute_message_action(
            db,
            PluginExecutionRequest(action="execute", config=base_config, payload=quoted_payload, context=make_context("admin_wx_1", 101)),
        )
        assert collected.ok is True
        assert "已收录第 1 条Bug" in collected.output["replies"][0]["content"]

        # 3. 管理员触发「研发分析」汇总需求池 + 近期群聊（含引用）
        dispatched = plugin_mod.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config=base_config,
                payload={
                    "command_name": "研发分析",
                    "command_args": "",
                    "conversation_external_id": "wx_group_dev@chatroom",
                    "normalized_event": {"sender": {"name": "技术负责人"}},
                },
                context=make_context("admin_wx_1", 102),
            ),
        )
        assert dispatched.ok is True
        assert "tb_demo_001" in dispatched.output["replies"][0]["content"]
        submit_call = fake_http.calls[0]
        assert submit_call["headers"]["Authorization"] == "Bearer tbk_dev_secret"
        assert "刷新页面后偶尔被踢回登录页" in submit_call["json_body"]["context"]
        assert "[引用 测试同学:" in submit_call["json_body"]["context"]

        # 4. rCodex 分析完成后，定时轮询自动推送方案回原群，且二次轮询不重复推送
        fake_http.task_state["status"] = "awaiting_confirmation"
        sched_ctx = PluginExecutionContext(
            tenant_id=rcodex_env["tenant_id"],
            binding_id=rcodex_env["binding_id"],
            bot_id=rcodex_env["bot_id"],
        )
        poll1 = plugin_mod.execute_scheduled_action(
            db, PluginExecutionRequest(action="poll_tasks", config=base_config, context=sched_ctx)
        )
        assert poll1.output["notified"] == 1

        poll2 = plugin_mod.execute_scheduled_action(
            db, PluginExecutionRequest(action="poll_tasks", config=base_config, context=sched_ctx)
        )
        assert poll2.output["notified"] == 0

        # 5. 管理员省略单号直接发送「确认执行 先只做 P0」
        confirmed = plugin_mod.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config=base_config,
                payload={
                    "command_name": "确认执行",
                    "command_args": "先只做 P0",
                    "normalized_event": {"sender": {"name": "技术负责人"}},
                },
                context=make_context("admin_wx_1", 103),
            ),
        )
        assert confirmed.ok is True
        assert any(call["url"].endswith("/tasks/tb_demo_001/confirm") for call in fake_http.calls)

        # 6. 研发中遇到审批 -> 定时轮询推送 -> 管理员群里「允许审批」
        fake_http.task_state["status"] = "waiting_approval"
        fake_http.task_state["pendingApproval"] = {"approvalId": "apr_99", "summary": "执行 npm test", "command": "npm test"}
        poll3 = plugin_mod.execute_scheduled_action(
            db, PluginExecutionRequest(action="poll_tasks", config=base_config, context=sched_ctx)
        )
        assert poll3.output["notified"] == 1

        approved = plugin_mod.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config=base_config,
                payload={"command_name": "允许审批", "command_args": "", "normalized_event": {"sender": {"name": "技术负责人"}}},
                context=make_context("admin_wx_1", 104),
            ),
        )
        assert approved.ok is True
        assert any(call["url"].endswith("/approvals/apr_99") for call in fake_http.calls)

        # 7. 研发完成 -> 定时轮询回发结果、清空已消费需求池并移出活跃表
        fake_http.task_state["status"] = "completed"
        poll4 = plugin_mod.execute_scheduled_action(
            db, PluginExecutionRequest(action="poll_tasks", config=base_config, context=sched_ctx)
        )
        assert poll4.output["notified"] == 1
        assert poll4.output["remaining"] == 0

        jobs = db.scalars(select(TaskJob).where(TaskJob.related_type == "rcodex_taskbot")).all()
        assert len(jobs) == 3  # 方案就绪 + 权限审批 + 研发完成
        for job in jobs:
            parsed = json.loads(job.payload_json) if isinstance(job.payload_json, str) else (job.payload_json or {})
            inner = parsed.get("payload") or {}
            assert inner.get("external_id") == "wx_group_dev@chatroom"
            assert inner.get("receiver_id") == "wx_group_dev@chatroom"
            assert inner.get("chat_type") == "group"

        # 已消费的需求池应已清空
        listed = plugin_mod.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config=base_config,
                payload={"command_name": "需求列表", "command_args": ""},
                context=make_context("admin_wx_1", 105),
            ),
        )
        assert "需求池为空" in listed.output["replies"][0]["content"]



def test_plugin_webhook_generic_ingress_and_rcodex_hmac_realtime_push(rcodex_env, monkeypatch):
    import hashlib
    import hmac
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import plugin_webhooks as webhook_api_mod
    from app.services.crud import update_binding_config
    from plugins.rcodex_taskbot import plugin as plugin_mod

    service_mod = plugin_mod._service
    client_mod = service_mod._client_module

    fake_http = FakeHttpClient()
    monkeypatch.setattr(client_mod, "PluginHttpClient", lambda: fake_http)
    monkeypatch.setattr(webhook_api_mod, "SessionLocal", rcodex_env["factory"])
    monkeypatch.setattr(webhook_api_mod, "TenantSessionLocal", rcodex_env["factory"])
    webhook_api_mod.reset_plugin_webhook_rate_limits()

    secret = "whsec_demo_super_secret_key"
    binding_id = rcodex_env["binding_id"]
    tenant_id = rcodex_env["tenant_id"]

    # 为绑定写入加密的 webhook_secret 与基础配置，并先派发一个任务进入活跃注册表
    with tenant_scope(tenant_id), tenant_session(rcodex_env["factory"]) as db:
        bp = db.get(BotPlugin, binding_id)
        update_binding_config(
            db,
            bp,
            "enabled",
            json.dumps(
                {
                    "bot_id": "rcodex-dev",
                    "admin_sender_ids": ["admin_wx_1"],
                    "auto_poll_enabled": True,
                    "render_as_image": False,
                    "webhook_callback_url": f"https://fulcrum.example.test/api/plugins/webhooks/{binding_id}",
                }
            ),
            secret_config_patch={
                "rcodex_base_url": "https://rcodex.example.test",
                "hook_token": "rcodex-dev=tbk_dev_secret",
                "webhook_secret": secret,
            },
        )

        dispatch_ctx = PluginExecutionContext(
            tenant_id=tenant_id,
            binding_id=binding_id,
            bot_id=rcodex_env["bot_id"],
            channel_id=rcodex_env["channel_id"],
            conversation_id=rcodex_env["conversation_id"],
            message_id=201,
            sender_id="admin_wx_1",
            channel_type="wechat_webridge",
            chat_type="group",
            message_type="text",
        )
        dispatched = plugin_mod.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config={
                    "rcodex_base_url": "https://rcodex.example.test",
                    "hook_token": "rcodex-dev=tbk_dev_secret",
                    "bot_id": "rcodex-dev",
                    "admin_sender_ids": ["admin_wx_1"],
                    "webhook_callback_url": f"https://fulcrum.example.test/api/plugins/webhooks/{binding_id}",
                },
                payload={"command_name": "研发分析", "command_args": "排查登录超时"},
                context=dispatch_ctx,
            ),
        )
        assert dispatched.ok is True
        assert fake_http.calls[0]["json_body"]["callbackUrl"] == f"https://fulcrum.example.test/api/plugins/webhooks/{binding_id}"
        db.commit()

    mini_app = FastAPI()
    mini_app.include_router(webhook_api_mod.router)
    http = TestClient(mini_app)

    def sign(body_str: str, ts: str) -> str:
        digest = hmac.new(secret.encode("utf-8"), f"{ts}\n{body_str}".encode("utf-8"), hashlib.sha256).hexdigest()
        return f"sha256={digest}"

    now_ts = str(int(time.time()))

    # 1. 不存在的绑定返回 404
    missing_resp = http.post("/api/plugins/webhooks/999999", content=b"{}")
    assert missing_resp.status_code == 404

    # 2. 错误签名被拒绝（401）
    test_body = json.dumps({"event": "taskbot.test", "data": {"botId": "rcodex-dev"}})
    bad_sig_resp = http.post(
        f"/api/plugins/webhooks/{binding_id}",
        content=test_body.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-TaskBot-Event": "taskbot.test",
            "X-TaskBot-Timestamp": now_ts,
            "X-TaskBot-Signature": "sha256=deadbeef",
        },
    )
    assert bad_sig_resp.status_code == 401

    # 3. 合法签名的 taskbot.test 返回 200
    ok_test_resp = http.post(
        f"/api/plugins/webhooks/{binding_id}",
        content=test_body.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-TaskBot-Event": "taskbot.test",
            "X-TaskBot-Timestamp": now_ts,
            "X-TaskBot-Signature": sign(test_body, now_ts),
        },
    )
    assert ok_test_resp.status_code == 200
    assert ok_test_resp.json()["ok"] is True

    # 4. 实时收到 task.plan_ready 立即推回原群，且后续兜底轮询不再重复推
    plan_body = json.dumps(
        {
            "deliveryId": "dlv_1",
            "event": "task.plan_ready",
            "data": {
                "taskId": "tb_demo_001",
                "title": "排查登录超时",
                "status": "awaiting_confirmation",
                "planMarkdown": "## 优先级方案\n- P0: 修复 Token 刷新锁竞争",
            },
        }
    )
    plan_resp = http.post(
        f"/api/plugins/webhooks/{binding_id}",
        content=plan_body.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-TaskBot-Event": "task.plan_ready",
            "X-TaskBot-Timestamp": now_ts,
            "X-TaskBot-Signature": sign(plan_body, now_ts),
        },
    )
    assert plan_resp.status_code == 200

    with tenant_scope(tenant_id), tenant_session(rcodex_env["factory"]) as db:
        jobs_after_hook = db.scalars(select(TaskJob).where(TaskJob.related_type == "rcodex_taskbot")).all()
        assert len(jobs_after_hook) == 1
        inner = json.loads(jobs_after_hook[0].payload_json)["payload"]
        assert inner["external_id"] == "wx_group_dev@chatroom"
        assert "修复 Token 刷新锁竞争" in inner["content"]

        # 兜底轮询见到同一状态不重复推送
        fake_http.task_state["status"] = "awaiting_confirmation"
        sched_ctx = PluginExecutionContext(tenant_id=tenant_id, binding_id=binding_id, bot_id=rcodex_env["bot_id"])
        poll_res = plugin_mod.execute_scheduled_action(
            db,
            PluginExecutionRequest(
                action="poll_tasks",
                config={
                    "rcodex_base_url": "https://rcodex.example.test",
                    "hook_token": "rcodex-dev=tbk_dev_secret",
                    "bot_id": "rcodex-dev",
                    "auto_poll_enabled": True,
                },
                context=sched_ctx,
            ),
        )
        assert poll_res.output["notified"] == 0


def test_rcodex_taskbot_webhook_renders_long_image_and_claims_webridge_send_image(rcodex_env, monkeypatch, tmp_path):
    """开启长图后，实时 Webhook 渲染 Markdown 长图并经微桥出站队列正确下发 send_image + 文本提示。"""

    import hashlib
    import hmac
    import time

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import plugin_webhooks as webhook_api_mod
    from app.core.settings import settings
    from app.models.entities import BotPlugin, Channel
    from app.services import outbound_files
    from app.services.crud import update_binding_config
    from app.services import plugin_directory
    from app.services.web_screenshots import ScreenshotResult
    from app.services.wechat_webridge import service as webridge_service
    from plugins.rcodex_taskbot import plugin as plugin_mod

    service_mod = plugin_mod._service
    client_mod = service_mod._client_module
    loaded_plugin = plugin_directory.load_directory_plugin("rcodex_taskbot", force=True)

    fake_http = FakeHttpClient()
    fake_png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    captured_html: list[str] = []

    def fake_capture(req):
        captured_html.append(req.html)
        return ScreenshotResult(content=fake_png, media_type="image/png", width=840, height=1200, elapsed_ms=120)

    monkeypatch.setattr(client_mod, "PluginHttpClient", lambda: fake_http)
    monkeypatch.setattr(service_mod, "capture_screenshot", fake_capture)
    monkeypatch.setattr(loaded_plugin.instance._module._service, "capture_screenshot", fake_capture)
    monkeypatch.setattr(webhook_api_mod, "SessionLocal", rcodex_env["factory"])
    monkeypatch.setattr(webhook_api_mod, "TenantSessionLocal", rcodex_env["factory"])
    monkeypatch.setattr(settings, "public_base_url", "http://fulcrum.example.test:8280")
    monkeypatch.setattr(settings, "data_dir", str(tmp_path))
    monkeypatch.setattr(outbound_files, "OUTBOUND_FILE_ROOT", tmp_path / "tenants")
    monkeypatch.setattr(webridge_service, "identity_matches", lambda *_: True)
    monkeypatch.setattr(webridge_service, "_poll_maintenance", lambda *_: None)
    webhook_api_mod.reset_plugin_webhook_rate_limits()

    fastapi_app = FastAPI()
    fastapi_app.include_router(webhook_api_mod.router)

    secret = "whsec_demo_image_secret_key"
    binding_id = rcodex_env["binding_id"]
    tenant_id = rcodex_env["tenant_id"]

    with tenant_scope(tenant_id), tenant_session(rcodex_env["factory"]) as db:
        bp = db.get(BotPlugin, binding_id)
        update_binding_config(
            db,
            bp,
            "enabled",
            json.dumps(
                {
                    "bot_id": "rcodex-dev",
                    "admin_sender_ids": ["admin_wx_1"],
                    "auto_poll_enabled": True,
                    "render_as_image": True,
                    "webhook_callback_url": f"http://fulcrum.example.test:8280/api/plugins/webhooks/{binding_id}",
                }
            ),
            secret_config_patch={
                "rcodex_base_url": "https://rcodex.example.test",
                "hook_token": "rcodex-dev=tbk_dev_secret",
                "webhook_secret": secret,
            },
        )
        dispatch_ctx = PluginExecutionContext(
            tenant_id=tenant_id,
            binding_id=binding_id,
            bot_id=rcodex_env["bot_id"],
            channel_id=rcodex_env["channel_id"],
            conversation_id=rcodex_env["conversation_id"],
            message_id=202,
            sender_id="admin_wx_1",
            channel_type="wechat_webridge",
            chat_type="group",
            message_type="text",
        )
        dispatched = plugin_mod.execute_message_action(
            db,
            PluginExecutionRequest(
                action="execute",
                config={
                    "rcodex_base_url": "https://rcodex.example.test",
                    "hook_token": "rcodex-dev=tbk_dev_secret",
                    "bot_id": "rcodex-dev",
                    "admin_sender_ids": ["admin_wx_1"],
                    "render_as_image": True,
                },
                payload={"command_name": "研发分析", "command_args": "整理表情引用 Bug"},
                context=dispatch_ctx,
            ),
        )
        assert dispatched.ok is True
        db.commit()

    def sign(body: str, ts: str) -> str:
        return "sha256=" + hmac.new(secret.encode("utf-8"), f"{ts}\n{body}".encode("utf-8"), hashlib.sha256).hexdigest()

    long_plan = "\n".join(
        [
            "## 优先级与根因分析",
            "- **P0**：修复表情引用发送失败问题，补齐 webridge 引用协议对 emoji md5 的透传解析。",
            "- **P1**：补充群聊跨群转发中表情图片媒体缓存命中失败时的兜底重试逻辑，避免消息丢失。",
            "- **P2**：完善定向单元测试与回归用例，覆盖普通文本引用、表情引用与图片引用三类常见路径。",
        ]
    )
    now_ts = str(int(time.time()))
    plan_body = json.dumps(
        {
            "deliveryId": "dlv_img_1",
            "event": "task.plan_ready",
            "data": {
                "taskId": "tb_demo_001",
                "title": "整理表情引用 Bug",
                "status": "awaiting_confirmation",
                "planMarkdown": long_plan,
            },
        },
        ensure_ascii=False,
    )

    http = TestClient(fastapi_app)
    resp = http.post(
        f"/api/plugins/webhooks/{binding_id}",
        content=plan_body.encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-TaskBot-Event": "task.plan_ready",
            "X-TaskBot-Timestamp": now_ts,
            "X-TaskBot-Signature": sign(plan_body, now_ts),
        },
    )
    assert resp.status_code == 200
    assert captured_html and "优先级与根因分析" in captured_html[0]

    with tenant_scope(tenant_id), tenant_session(rcodex_env["factory"]) as db:
        jobs = db.scalars(
            select(TaskJob).where(TaskJob.related_type == "rcodex_taskbot").order_by(TaskJob.id.asc())
        ).all()
        assert len(jobs) == 2
        img_payload = json.loads(jobs[0].payload_json)["payload"]
        assert img_payload["message_type"] == "image"
        assert "base64" not in img_payload
        assert img_payload["image_url"].startswith(f"http://fulcrum.example.test:8280/outbound-files/{rcodex_env['channel_id']}/")

        channel = db.get(Channel, rcodex_env["channel_id"])
        commands = webridge_service.claim_commands(db, channel, {}, limit=5)
        assert [cmd["command_name"] for cmd in commands] == ["send_image", "send_message"]
        assert commands[0]["args"]["receiver"] == "wx_group_dev@chatroom"
        assert commands[0]["args"]["image_path"] == img_payload["image_url"]
        assert "方案已生成（见图）" in commands[1]["args"]["content"]

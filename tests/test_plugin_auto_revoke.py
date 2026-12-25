"""公共自动撤回：有界内存计时、真实发送回执、幂等及消息归属，不连接生产手机。"""

from __future__ import annotations

import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.time import now_shanghai
from app.models.entities import Message, TaskJob
from app.services import plugin_auto_revoke as revoke, plugin_directory
from app.services.message_actions import settle_revoke
from app.services.wechat_webridge import service
from tests.test_webridge_outbound_record import env  # noqa: F401


POLICY = {"enabled": True, "min_seconds": 60, "max_seconds": 80}


@pytest.fixture(autouse=True)
def isolated_queue(monkeypatch):
    """每条测试使用自己的内存队列，不启动等待线程，也不污染应用全局计时状态。"""

    queue = revoke.AutoRevokeQueue()
    monkeypatch.setattr(revoke, "queue", queue)
    return queue


def _remember(queue, message_id=1, *, tenant_id=1, now=0, policy=None):
    return queue.remember(tenant_id=tenant_id, message_id=message_id,
        channel_id=1, conversation_id=3, policy=policy or POLICY, now=now)


def test_each_message_starts_after_confirmation_and_duplicate_receipts_do_not_reset(monkeypatch):
    """接收成功回执才取随机数；重复回执不延迟已安排的撤回。"""

    queue = revoke.AutoRevokeQueue()
    draws = iter((60, 80))
    monkeypatch.setattr(revoke.random, "randint", lambda low, high: next(draws))
    _remember(queue, 1)
    _remember(queue, 2)
    assert queue.take_due(now=100) == []
    queue.confirm(1, 1, ok=True, has_native_id=True, now=100)
    queue.confirm(1, 2, ok=True, has_native_id=True, now=100)
    queue.confirm(1, 1, ok=True, has_native_id=True, now=120)
    assert queue.take_due(now=159) == []
    assert [item.message_id for item in queue.take_due(now=160)] == [1]
    assert [item.message_id for item in queue.take_due(now=180)] == [2]
    assert len(queue) == 0


def test_capacity_receipt_timeout_failed_send_and_missing_ids_are_bounded():
    queue = revoke.AutoRevokeQueue(capacity=2)
    assert _remember(queue, 1) and _remember(queue, 2)
    assert not _remember(queue, 3)
    queue.confirm(1, 1, ok=False, has_native_id=True, now=1)
    queue.confirm(1, 2, ok=True, has_native_id=False, now=1)
    assert len(queue) == 0
    assert _remember(queue, 3)
    assert queue.take_due(now=revoke.RECEIPT_TIMEOUT_SECONDS + 1) == []
    assert len(queue) == 0
    queue.confirm(1, 3, ok=True, has_native_id=True, now=1000)
    assert len(queue) == 0  # 迟到回执不能复活已经过期的意图。


def test_bulk_countdowns_use_a_bounded_heap_and_deliver_in_batches(monkeypatch):
    """五千条同时计时只操作标量队列，不创建线程；批量领取不会重复或遗漏。"""

    queue = revoke.AutoRevokeQueue(capacity=5000)
    monkeypatch.setattr(revoke.random, "randint", lambda low, high: low)
    monkeypatch.setattr(revoke.threading, "Thread", lambda *args, **kwargs: pytest.fail("每条消息不得创建计时线程"))
    for index in range(5000):
        assert _remember(queue, index)
        queue.confirm(1, index, ok=True, has_native_id=True, now=1)
    assert queue.take_due(now=60) == []
    received = []
    while len(queue):
        batch = queue.take_due(now=61)
        assert 0 < len(batch) <= revoke.BATCH_SIZE
        received.extend(item.message_id for item in batch)
    assert len(received) == len(set(received)) == 5000
    # 旧的回执超时堆项会按阈值压缩，不随累计发送量无限增长。
    for index in range(10000, 15000):
        _remember(queue, index)
        queue.confirm(1, index, ok=False, has_native_id=False, now=1)
    assert len(queue._heap) <= 128
    queue.clear()
    assert queue._heap == []


def test_memory_keys_include_tenant_and_expired_ready_items_do_not_touch_database(monkeypatch):
    queue = revoke.AutoRevokeQueue()
    monkeypatch.setattr(revoke.random, "randint", lambda low, high: low)
    _remember(queue, 1, tenant_id=1)
    _remember(queue, 1, tenant_id=2)
    queue.confirm(1, 1, ok=True, has_native_id=True, now=1)
    assert queue.take_due(now=122) == []
    assert len(queue) == 1  # 第二个租户的同编号消息仍在等自己的回执。
    queue.clear()
    assert not queue.take_due(now=1000)


def test_worker_is_singleton_and_stop_discards_all_countdowns(monkeypatch, isolated_queue):
    """共享线程重复启动仍只有一个，停止时唤醒等待并丢弃内存，不创建恢复任务。"""

    _remember(isolated_queue)
    revoke.start_auto_revoke_worker()
    first = revoke._thread
    try:
        revoke.start_auto_revoke_worker()
        assert revoke._thread is first and first.is_alive()
    finally:
        revoke.stop_auto_revoke_worker()
    assert not first.is_alive() and len(isolated_queue) == 0


@pytest.mark.parametrize("patch", [
    {"min_seconds": 0}, {"max_seconds": 111}, {"min_seconds": 81},
    {"min_seconds": "60.5"}, {"min_seconds": True}, {"enabled": "maybe"},
    {"max_seconds": float("nan")}, {"unknown": True},
])
def test_invalid_policies_are_rejected(patch):
    with pytest.raises(ValueError):
        revoke.auto_revoke_policy({revoke.CONFIG_KEY: {**POLICY, **patch}})


def _reply(db, channel, conversation, *, policy=POLICY, message_type="text"):
    context = SimpleNamespace(
        plugin_code="message_sign", conversation_id=conversation.id,
        conversation_external_id=conversation.external_id, chat_type=conversation.chat_type,
        normalized_event={}, channel_type=channel.channel_type, message_type="text",
        binding_config={revoke.CONFIG_KEY: policy}, sender_id="wxid_a",
    )
    payload = {"message_type": message_type, "content": "测试回复"}
    if message_type == "image":
        payload["image_url"] = "https://example.test/image.png"
    result = plugin_directory._dispatch_auto_outbound_messages(db, SimpleNamespace(channel_id=channel.id),
        context, {"outbound_messages": [payload]})[0]
    assert result["ok"], result
    return db.get(Message, result["message_id"]), db.get(TaskJob, int(result["job_id"]))


@pytest.mark.parametrize("message_type", ["text", "image"])
def test_plugin_reply_receipt_schedules_in_memory_and_reuses_real_revoke_command(env, isolated_queue, monkeypatch, message_type):
    db, channel, conversation = env
    monkeypatch.setattr(revoke.random, "randint", lambda low, high: 60)
    message, job = _reply(db, channel, conversation, message_type=message_type)
    assert len(isolated_queue) == 1
    assert isolated_queue.take_due(now=time.monotonic() + 100) == []
    assert len(db.scalars(select(TaskJob)).all()) == 1  # 只有原发送命令，没有持久化计时任务。
    # 排队十分钟不消耗实际发送后的撤回窗口。
    from datetime import timedelta
    message.created_at = now_shanghai() - timedelta(minutes=10)
    service.settle_outbound_message(db, job, ok=True, result={"message_id": "native-001"})
    assert isolated_queue.take_due(now=time.monotonic() + 65) == []  # 未提交回执不触发。
    db.commit()
    due = isolated_queue.take_due(now=time.monotonic() + 65)
    assert len(due) == 1 and message.external_message_id == "native-001"
    assert "sent_at" in json.loads(message.raw_request_json)
    assert revoke.CONFIG_KEY not in json.loads(message.raw_request_json)
    assert revoke.execute_due_revoke(db, due[0])["ok"]
    db.commit()
    jobs = db.scalars(select(TaskJob).order_by(TaskJob.id)).all()
    assert len(jobs) == 2 and message.status == "sent"  # 只是请求撤回，不能提前隐藏。
    command = json.loads(jobs[-1].payload_json)
    assert command["revoke_message_id"] == message.id
    assert command["command"]["params"]["message_id"] == "native-001"
    assert revoke.execute_due_revoke(db, due[0])["ok"]
    db.commit()
    assert len(db.scalars(select(TaskJob)).all()) == 2  # 重复执行也只会有一条撤回命令。
    assert settle_revoke(db, jobs[-1], ok=True)
    db.commit()
    assert message.status == "revoked"


@pytest.mark.parametrize("ok,native_id", [(False, ""), (True, "")])
def test_failed_or_unidentifiable_sends_remove_the_memory_intent(env, isolated_queue, ok, native_id):
    db, channel, conversation = env
    message, job = _reply(db, channel, conversation)
    service.settle_outbound_message(db, job, ok=ok, result={"message_id": native_id})
    db.commit()
    assert len(isolated_queue) == 0
    assert isolated_queue.take_due(now=time.monotonic() + 80) == []
    assert len(db.scalars(select(TaskJob)).all()) == 1


def test_disabled_policy_does_not_keep_per_message_memory(env, isolated_queue):
    db, channel, conversation = env
    _reply(db, channel, conversation, policy={**POLICY, "enabled": False})
    assert len(isolated_queue) == 0


def test_rolled_back_send_registration_is_removed_without_waiting_for_ttl(env, isolated_queue):
    db, channel, conversation = env
    message = Message(tenant_id=channel.tenant_id, conversation_id=conversation.id,
        direction="out", content="不会提交的发送记录", status="sent", external_status="pending")
    db.add(message)
    db.flush()
    revoke.remember_outbound(channel, conversation, message, POLICY)
    assert len(isolated_queue) == 1
    db.rollback()
    assert len(isolated_queue) == 0


def test_receipt_finds_older_reply_among_many_pending_sends(env, isolated_queue):
    db, channel, conversation = env
    message, job = _reply(db, channel, conversation)
    db.add_all([Message(tenant_id=channel.tenant_id, conversation_id=conversation.id, direction="out",
        content="其他排队消息", status="sent", external_status="pending",
        raw_request_json=json.dumps({"request_id": f"other-{index}"})) for index in range(60)])
    db.commit()
    service.settle_outbound_message(db, job, ok=True, result={"message_id": "older-native"})
    db.commit()
    assert message.external_status == "sent" and message.external_message_id == "older-native"


def test_due_item_cannot_revoke_another_tenant_or_conversation(env, isolated_queue):
    db, channel, conversation = env
    message, job = _reply(db, channel, conversation)
    service.settle_outbound_message(db, job, ok=True, result={"message_id": "native-scope"})
    db.commit()
    item = isolated_queue.take_due(now=time.monotonic() + 81)[0]
    for forged in (replace(item, tenant_id=2), replace(item, conversation_id=999), replace(item, channel_id=999)):
        assert revoke.execute_due_revoke(db, forged)["reason"] == "message_scope_mismatch"
    assert len(db.scalars(select(TaskJob)).all()) == 1


@pytest.mark.parametrize("outcome", ["success", "denied", "timeout", "partial", "restart", "changed_account", "expired"])
def test_ipad_text_recall_shares_one_job_and_requires_a_confirmed_result(env, isolated_queue, monkeypatch, outcome):
    from app.core.tenant_context import tenant_scope
    from app.services import message_actions
    from app.services.channel_adapters.service import dispatch_outbound_message
    from app.services.channel_adapters.wechat_ipad import WechatIpadAdapter
    from app.services.wechat_ipad import recall

    db, channel, conversation = env
    channel.channel_type = conversation.channel_type = "wechat_ipad"
    channel.api_base = "https://provider.invalid"
    channel.adapter_config_json = '{"wxid":"bot"}'
    sent = int(now_shanghai().timestamp())
    row = {"Ret": 0, "ToUsetName": {"string": conversation.external_id},
           "NewMsgId": 2**60 + 1, "Createtime": sent, "ClientMsgid": 33}
    ack = {"Success": True, "Code": 0, "Data": {"BaseResponse": {"ret": 0}, "List": [row]}}
    monkeypatch.setattr(WechatIpadAdapter, "_post_json", lambda *args: ack)
    calls = []

    def post(self, target, endpoint, *, body):
        assert endpoint == "/api/Msg/Revoke" and target.api_base == channel.api_base
        calls.append(body)
        if outcome == "timeout":
            raise TimeoutError()
        return {"Success": True, "Code": 0, "Data": {"BaseResponse":
                {} if outcome == "partial" else {"ret": -1 if outcome == "denied" else 0}}}

    monkeypatch.setattr(recall.WechatIpadApiClient, "request_json", post)
    with tenant_scope(channel.tenant_id):
        msg, _ = dispatch_outbound_message(db, channel, conversation, {"content": "测试"}, auto_revoke=POLICY)
        assert msg.external_message_id == str(row["NewMsgId"])
        assert message_actions.request_revoke(db, channel, conversation, msg)["ok"]
        db.commit()
        item, = isolated_queue.take_due(now=time.monotonic() + 81)
        assert revoke.execute_due_revoke(db, item)["ok"]
        db.commit()
        job = db.scalars(select(TaskJob)).one()
        payload = json.loads(job.payload_json)
        if outcome == "restart":
            raw = json.loads(msg.raw_request_json)
            raw["revoke"]["state"] = "dispatching"
            msg.raw_request_json = json.dumps(raw)
        elif outcome == "changed_account":
            channel.adapter_config_json = '{"wxid":"different"}'
        elif outcome == "expired":
            row["Createtime"] -= 121
            msg.raw_response_json = json.dumps(ack)
        db.commit()
        recall.process(db, job, payload)
        expected = {"success": "revoked", "denied": "failed", "changed_account": "failed", "expired": "failed"}.get(outcome, "unknown")
        assert json.loads(msg.raw_request_json)["revoke"]["state"] == expected
        assert (msg.status == "revoked") == (expected == "revoked")
        assert job.status == ("completed" if outcome == "success" else "failed")
        recall.process(db, job, payload)
        assert calls == ([] if outcome in {"restart", "changed_account", "expired"} else [
            {"Wxid": "bot", "ToUserName": conversation.external_id, "NewMsgId": 2**60 + 1,
             "CreateTime": sent, "ClientMsgId": 33}])


def test_guga_receipt_saves_native_ids_and_uses_same_countdown(env, isolated_queue):
    """咕嘎消息使用手机本地/服务器编号，不能拿请求 UUID 冒充撤回编号。"""

    from app.services.channel_adapters.service import dispatch_outbound_message
    from app.services.guga_agent import service as guga

    db, channel, conversation = env
    channel.channel_type = conversation.channel_type = "wechat_gugatool"
    channel.runtime_info_json = json.dumps({"guga_agent": {
        "device_id": "g1", "session_id": "s1", "account_id": "wxid_bot",
    }})
    db.commit()
    message, result = dispatch_outbound_message(db, channel, conversation,
        {"message_type": "text", "content": "咕嘎回复"}, auto_revoke=POLICY)
    assert result["ok"], result
    job = db.scalar(select(TaskJob).order_by(TaskJob.id.desc()))
    guga._settle_outbound_message(db, job, ok=True, result={"Data": {"LocalId": 33300, "MsgSvrId": 9000001}})
    db.commit()
    item = isolated_queue.take_due(now=time.monotonic() + 81)[0]
    assert revoke.execute_due_revoke(db, item)["ok"]
    db.commit()
    revoke_job = db.scalar(select(TaskJob).order_by(TaskJob.id.desc()))
    params = json.loads(revoke_job.payload_json)["command"]["params"]
    assert params["ToWxid"] == conversation.external_id
    assert params["LocalId"] == 33300 and params["MsgSvrId"] == 9000001


@pytest.mark.parametrize("kind", ["wechat_webridge", "wechat_gugatool"])
def test_queued_manual_and_scheduled_replies_use_current_group_policy(env, isolated_queue, kind):
    """主动发送的队列入口同样应用群策略，插件载荷不能覆盖平台开关。"""

    from app.models.entities import BotPlugin, Chatroom, GroupPluginScope
    from app.services.async_workers import _process_outbound_dispatch_job
    from app.services.outbound_batch import enqueue_outbound_job
    from app.services.task_queue import parse_job_payload

    db, channel, conversation = env
    channel.channel_type = conversation.channel_type = kind
    conversation.chat_type = "group"
    if kind == "wechat_gugatool":
        channel.runtime_info_json = json.dumps({"guga_agent": {
            "device_id":"g1", "session_id":"s1", "account_id":"wxid_bot"}})
    binding = db.scalar(select(BotPlugin))
    binding.config_json = json.dumps({revoke.CONFIG_KEY: POLICY})
    room = Chatroom(tenant_id=channel.tenant_id, bot_id=channel.bot_id, channel_id=channel.id,
        external_id=conversation.external_id, name="撤回覆盖测试群", is_active=True, management_status="enabled")
    db.add(room)
    db.flush()
    scope = GroupPluginScope(tenant_id=channel.tenant_id, channel_id=channel.id, chatroom_id=room.id,
        bot_plugin_id=binding.id, enabled=True, scope_status="overridden",
        config_override_json=json.dumps({revoke.CONFIG_KEY: {"enabled":False}}))
    db.add(scope)
    db.commit()

    def send():
        job = enqueue_outbound_job(db, channel=channel, conversation=conversation,
            payload={"message_type":"text", "content":"主动回复", revoke.CONFIG_KEY: POLICY},
            plugin_code="message_sign", related_type="bot_plugin", related_id=binding.id, priority=90)
        db.commit()
        payload = parse_job_payload(job)
        assert "auto_revoke" not in payload
        return _process_outbound_dispatch_job(db, job, payload)

    assert send()["adapter_result"]["ok"]
    assert len(isolated_queue) == 0
    scope.config_override_json = json.dumps({revoke.CONFIG_KEY: {"enabled":True, "min_seconds":5}})
    db.commit()
    result = send()
    assert result["adapter_result"]["ok"] and len(isolated_queue) == 1
    message = db.get(Message, result["message_id"])
    assert revoke.CONFIG_KEY not in json.loads(message.raw_request_json)
    isolated_queue.clear()  # 重启允许丢弃，数据库记录不会重建计时任务。
    assert isolated_queue.take_due(now=time.monotonic() + 1000) == []


def test_error_reply_auto_revoke_policy_defaults_validation_and_merge(monkeypatch):
    from app.core.settings import settings

    assert settings.error_reply_auto_revoke_enabled is True
    assert settings.error_reply_auto_revoke_min_seconds == 20
    assert settings.error_reply_auto_revoke_max_seconds == 30
    assert revoke.error_reply_auto_revoke_policy() == {"enabled": True, "min_seconds": 20, "max_seconds": 30}

    # 无效全局配置复用 1~110 秒与区间校验。
    monkeypatch.setattr(settings, "error_reply_auto_revoke_min_seconds", 40)
    monkeypatch.setattr(settings, "error_reply_auto_revoke_max_seconds", 30)
    with pytest.raises(ValueError):
        revoke.error_reply_auto_revoke_policy()

    monkeypatch.setattr(settings, "error_reply_auto_revoke_min_seconds", 20)
    monkeypatch.setattr(settings, "error_reply_auto_revoke_max_seconds", 30)

    # 非异常回复不受全局异常撤回影响。
    assert revoke.merge_auto_revoke_policy(None, is_error_reply=False) == revoke.DEFAULT_POLICY
    assert revoke.merge_auto_revoke_policy(POLICY, is_error_reply=False) == POLICY

    # 仅异常策略开启 -> 20~30；两者同时开启 -> 各取更短区间。
    assert revoke.merge_auto_revoke_policy({"enabled": False, "min_seconds": 60, "max_seconds": 80}, is_error_reply=True) == {
        "enabled": True, "min_seconds": 20, "max_seconds": 30,
    }
    assert revoke.merge_auto_revoke_policy({"enabled": True, "min_seconds": 60, "max_seconds": 80}, is_error_reply=True) == {
        "enabled": True, "min_seconds": 20, "max_seconds": 30,
    }
    assert revoke.merge_auto_revoke_policy({"enabled": True, "min_seconds": 5, "max_seconds": 10}, is_error_reply=True) == {
        "enabled": True, "min_seconds": 5, "max_seconds": 10,
    }
    assert revoke.merge_auto_revoke_policy({"enabled": True, "min_seconds": 5, "max_seconds": 60}, is_error_reply=True) == {
        "enabled": True, "min_seconds": 5, "max_seconds": 30,
    }

    # 全局异常开关关闭后退回插件自身策略。
    monkeypatch.setattr(settings, "error_reply_auto_revoke_enabled", False)
    assert revoke.merge_auto_revoke_policy({"enabled": False, "min_seconds": 60, "max_seconds": 80}, is_error_reply=True) == {
        "enabled": False, "min_seconds": 60, "max_seconds": 80,
    }
    assert revoke.merge_auto_revoke_policy(POLICY, is_error_reply=True) == POLICY


def test_webridge_error_reply_auto_revoke_merges_and_respects_toggle(env, isolated_queue, monkeypatch):
    from app.core.settings import settings

    db, channel, conversation = env
    monkeypatch.setattr(settings, "error_reply_auto_revoke_enabled", True)
    monkeypatch.setattr(settings, "error_reply_auto_revoke_min_seconds", 20)
    monkeypatch.setattr(settings, "error_reply_auto_revoke_max_seconds", 30)

    def dispatch(policy, *, is_error_reply: bool, text: str = "回复"):
        ctx = SimpleNamespace(
            plugin_code="douyin_parser", conversation_id=conversation.id,
            conversation_external_id=conversation.external_id, chat_type=conversation.chat_type,
            normalized_event={}, channel_type=channel.channel_type, message_type="text",
            binding_config={revoke.CONFIG_KEY: policy}, sender_id="wxid_a",
        )
        res = plugin_directory._dispatch_auto_outbound_messages(
            db, SimpleNamespace(channel_id=channel.id), ctx, {"reply_text": text},
            is_error_reply=is_error_reply,
        )[0]
        assert res["ok"], res
        return res["message_id"]

    # 正常回复且插件未开撤回 -> 不入撤回队列。
    dispatch({"enabled": False, "min_seconds": 60, "max_seconds": 80}, is_error_reply=False, text="正常")
    assert len(isolated_queue) == 0

    # 异常回复且插件未开撤回 -> 按全局 20~30 秒入队。
    err_msg_id = dispatch({"enabled": False, "min_seconds": 60, "max_seconds": 80}, is_error_reply=True, text="参数错误")
    item = isolated_queue._items[(int(channel.tenant_id), int(err_msg_id))]
    assert (item.min_seconds, item.max_seconds) == (20, 30)

    # 插件全量撤回 60~80 与全局 20~30 同时命中 -> 取更短区间 20~30。
    merged_msg_id = dispatch(POLICY, is_error_reply=True, text="异常合并")
    merged_item = isolated_queue._items[(int(channel.tenant_id), int(merged_msg_id))]
    assert (merged_item.min_seconds, merged_item.max_seconds) == (20, 30)

    # 关闭全局开关 -> 异常回复不再触发撤回。
    isolated_queue.clear()
    monkeypatch.setattr(settings, "error_reply_auto_revoke_enabled", False)
    dispatch({"enabled": False, "min_seconds": 60, "max_seconds": 80}, is_error_reply=True, text="关闭后不撤")
    assert len(isolated_queue) == 0

    # 不支持撤回的渠道（如 telegram）静默跳过。
    monkeypatch.setattr(settings, "error_reply_auto_revoke_enabled", True)
    channel.channel_type = conversation.channel_type = "telegram"
    db.commit()
    res = plugin_directory._dispatch_auto_outbound_messages(
        db,
        SimpleNamespace(channel_id=channel.id),
        SimpleNamespace(
            plugin_code="douyin_parser", conversation_id=conversation.id,
            conversation_external_id=conversation.external_id, chat_type=conversation.chat_type,
            normalized_event={}, channel_type="telegram", message_type="text",
            binding_config={}, sender_id="wxid_a",
        ),
        {"reply_text": "不支持撤回渠道报错"},
        is_error_reply=True,
    )
    assert res[0]["ok"] and len(isolated_queue) == 0


def test_async_outbound_queue_error_reply_merges_at_send_time_and_isolates_normal(env, isolated_queue, monkeypatch):
    from app.core.settings import settings
    from app.models.entities import BotPlugin
    from app.services.async_workers import _process_outbound_dispatch_job
    from app.services.task_queue import parse_job_payload

    db, channel, conversation = env
    channel.channel_type = conversation.channel_type = "wechat_gugatool"
    channel.runtime_info_json = json.dumps({"guga_agent": {
        "device_id": "g1", "session_id": "s1", "account_id": "wxid_bot",
    }})
    binding = db.scalar(select(BotPlugin))
    binding.config_json = json.dumps({revoke.CONFIG_KEY: POLICY})
    db.commit()

    monkeypatch.setattr(settings, "error_reply_auto_revoke_enabled", True)
    monkeypatch.setattr(settings, "error_reply_auto_revoke_min_seconds", 20)
    monkeypatch.setattr(settings, "error_reply_auto_revoke_max_seconds", 30)

    def enqueue_and_check(plugin_code: str, *, is_error_reply: bool, text: str):
        ctx = SimpleNamespace(
            plugin_code=plugin_code, conversation_id=conversation.id,
            conversation_external_id=conversation.external_id, chat_type=conversation.chat_type,
            normalized_event={}, channel_type="wechat_gugatool", message_type="text",
            binding_config={}, sender_id="wxid_a",
        )
        res = plugin_directory._dispatch_auto_outbound_messages(
            db, SimpleNamespace(channel_id=channel.id), ctx, {"reply_text": text},
            is_error_reply=is_error_reply,
        )[0]
        job = db.get(TaskJob, int(res["job_id"]))
        job_payload = parse_job_payload(job)
        assert "auto_revoke" not in job_payload  # 不把策略写死进队列载荷。
        assert bool(job_payload.get("is_error_reply")) is is_error_reply
        return job, job_payload

    # 1) 插件全量 60~80 + 全局异常 20~30 -> 出站 worker 发送时实时取更短 20~30。
    err_job, err_payload = enqueue_and_check("douyin_parser", is_error_reply=True, text="解析失败")
    err_out = _process_outbound_dispatch_job(db, err_job, err_payload)
    assert err_out["adapter_result"]["ok"]
    err_item = isolated_queue._items[(int(channel.tenant_id), int(err_out["message_id"]))]
    assert (err_item.min_seconds, err_item.max_seconds) == (20, 30)

    # 2) AI 报错（无 BotPlugin 绑定）入队后，发送前关闭全局开关 -> 不撤回；开启 -> 20~30。
    ai_err_job, ai_err_payload = enqueue_and_check("ai_dispatch", is_error_reply=True, text="AI 报错")
    monkeypatch.setattr(settings, "error_reply_auto_revoke_enabled", False)
    ai_err_out_off = _process_outbound_dispatch_job(db, ai_err_job, ai_err_payload)
    assert (int(channel.tenant_id), int(ai_err_out_off["message_id"])) not in isolated_queue._items

    monkeypatch.setattr(settings, "error_reply_auto_revoke_enabled", True)
    ai_err_job2, ai_err_payload2 = enqueue_and_check("ai_dispatch", is_error_reply=True, text="AI 报错2")
    ai_err_out_on = _process_outbound_dispatch_job(db, ai_err_job2, ai_err_payload2)
    ai_err_item = isolated_queue._items[(int(channel.tenant_id), int(ai_err_out_on["message_id"]))]
    assert (ai_err_item.min_seconds, ai_err_item.max_seconds) == (20, 30)

    # 3) AI 正常回复 -> 不撤回。
    ai_ok_job, ai_ok_payload = enqueue_and_check("ai_dispatch", is_error_reply=False, text="AI 正常回复")
    ai_ok_out = _process_outbound_dispatch_job(db, ai_ok_job, ai_ok_payload)
    assert (int(channel.tenant_id), int(ai_ok_out["message_id"])) not in isolated_queue._items


def test_plugin_execution_and_ai_and_group_feature_mark_only_errors_for_revoke(env, isolated_queue, monkeypatch):
    from app.core.settings import settings
    from app.models.entities import BotPlugin, Chatroom
    from app.services import ai_dispatch, ai_drawing_jobs, ai_intent_worker
    from app.services.group_features.dispatch import dispatch_group_features
    from app.services.group_features.store import save_state
    from app.services.plugin_runtime.contracts import PluginExecutionResult

    db, channel, conversation = env
    conversation.chat_type = "group"
    db.commit()
    monkeypatch.setattr(settings, "error_reply_auto_revoke_enabled", True)
    monkeypatch.setattr(settings, "error_reply_auto_revoke_min_seconds", 20)
    monkeypatch.setattr(settings, "error_reply_auto_revoke_max_seconds", 30)

    # A) handle_event & execute_message: ok=False 标记异常撤回，ok=True 不标记。
    binding = db.scalar(select(BotPlugin))
    candidate = plugin_directory.PluginDispatchCandidate(
        binding_id=binding.id, plugin_id=binding.plugin_id, plugin_code="douyin_parser",
        plugin_type="message", priority=10, consume_policy="stop", timeout_ms=5000, entrypoint_name="plugin.py",
    )
    static_ctx = plugin_directory.PluginDispatchContext(
        tenant_id=channel.tenant_id, bot_id=channel.bot_id, channel_id=channel.id,
        channel_type=channel.channel_type, chat_type="group", message_type="text",
        conversation_external_id=conversation.external_id,
    )
    monkeypatch.setattr(plugin_directory, "_start_channel_typing_indicator", lambda *a, **kw: None)
    monkeypatch.setattr("app.services.plugin_runtime.registry.get_plugin_runtime_definition", lambda _code: None)

    handler_results = iter([
        {"ok": False, "status": "error", "message": "err", "output": {"reply_text": "插件目录报错"}},
        {"ok": True, "status": "completed", "message": "ok", "output": {"reply_text": "插件目录正常"}},
    ])
    monkeypatch.setattr(plugin_directory, "load_directory_plugin", lambda _code: SimpleNamespace(
        supports_handler=True,
        instance=SimpleNamespace(handle_event=lambda _ctx: next(handler_results)),
    ))
    exec_err = plugin_directory._execute_candidate(
        db, static_ctx, candidate, binding, {}, raw_event_id=None,
        conversation_id=conversation.id, message_id=None, command_name=None, matched_keyword=None,
    )
    exec_ok = plugin_directory._execute_candidate(
        db, static_ctx, candidate, binding, {}, raw_event_id=None,
        conversation_id=conversation.id, message_id=None, command_name=None, matched_keyword=None,
    )
    assert len(isolated_queue) == 1
    assert (int(channel.tenant_id), int(exec_err.debug["auto_outbound"][0]["message_id"])) in isolated_queue._items
    assert (int(channel.tenant_id), int(exec_ok.debug["auto_outbound"][0]["message_id"])) not in isolated_queue._items

    isolated_queue.clear()
    monkeypatch.setattr(plugin_directory, "load_directory_plugin", lambda _code: None)
    monkeypatch.setattr("app.services.plugin_runtime.registry.get_plugin_runtime_definition", lambda _code: SimpleNamespace(supports_execution=True))
    runtime_results = iter([
        PluginExecutionResult(ok=False, status="error", message="fail", output={"reply_text": "运行时报错"}),
        PluginExecutionResult(ok=True, status="completed", message="ok", output={"reply_text": "运行时正常"}),
    ])
    monkeypatch.setattr("app.services.plugin_runtime.service.execute_binding_message_action", lambda *a, **kw: next(runtime_results))
    rt_err = plugin_directory._execute_candidate(
        db, static_ctx, candidate, binding, {}, raw_event_id=None,
        conversation_id=conversation.id, message_id=None, command_name=None, matched_keyword=None,
    )
    rt_ok = plugin_directory._execute_candidate(
        db, static_ctx, candidate, binding, {}, raw_event_id=None,
        conversation_id=conversation.id, message_id=None, command_name=None, matched_keyword=None,
    )
    assert len(isolated_queue) == 1
    assert (int(channel.tenant_id), int(rt_err.debug["auto_outbound"][0]["message_id"])) in isolated_queue._items
    assert (int(channel.tenant_id), int(rt_ok.debug["auto_outbound"][0]["message_id"])) not in isolated_queue._items

    # B) AI intent worker: status == "error" 撤回，chatted/asked 不撤回。
    isolated_queue.clear()
    monkeypatch.setattr(ai_dispatch, "record_decision", lambda *a, **kw: None)
    ai_event = {
        "conversation": {"chat_type": "group", "external_id": conversation.external_id},
        "message": {"message_type": "text", "content": "hi", "sender_id": "wxid_u"},
    }
    ai_payload = {"channel_id": channel.id, "conversation_id": conversation.id, "normalized_event": ai_event}
    ai_intent_worker._deliver(db, ai_payload, ai_dispatch.AiIntent(status="error", reason="boom"), chat_reply="模型错误")
    assert len(isolated_queue) == 1
    ai_intent_worker._deliver(db, ai_payload, ai_dispatch.AiIntent(status="chatted", reason="ok"), chat_reply="正常聊天")
    ai_intent_worker._deliver(db, ai_payload, ai_dispatch.AiIntent(status="asked", question="要查哪个城市？"))
    assert len(isolated_queue) == 1  # 仅 error 那条入撤回队列，用户入站消息也不在其中。

    # C) AI drawing jobs: error 非空进入撤回队列，正常生图不进入。
    isolated_queue.clear()
    user_msg = Message(
        tenant_id=channel.tenant_id, conversation_id=conversation.id, direction="in",
        sender_id="wxid_u", content="画一只猫", message_type="text", status="received", external_status="received",
    )
    db.add(user_msg)
    db.commit()
    draw_job = TaskJob(tenant_id=channel.tenant_id, job_type="ai_intent", status="running", payload_json="{}")
    db.add(draw_job)
    db.commit()
    draw_event = {
        "conversation": {"chat_type": "group", "external_id": conversation.external_id},
        "message": {"message_type": "text", "content": "画一只猫", "sender_id": "wxid_u"},
    }
    draw_payload = {
        "channel_id": channel.id, "conversation_id": conversation.id,
        "message_id": user_msg.id, "normalized_event": draw_event,
    }
    from app.core.db import TenantSessionLocal
    from contextlib import contextmanager

    @contextmanager
    def _reuse_session():
        yield db

    monkeypatch.setattr(ai_drawing_jobs, "tenant_session", lambda _sf: _reuse_session())
    monkeypatch.setattr(ai_drawing_jobs, "_resolution", lambda *a: SimpleNamespace(
        chat_enabled=True, image_config=SimpleNamespace(model="img"), setting=SimpleNamespace(image_daily_limit=10),
    ))
    monkeypatch.setattr(ai_drawing_jobs, "_owned_message", lambda _db, _p: (channel, conversation, user_msg))
    drawing_err = ai_drawing_jobs.DrawingInput(
        request=SimpleNamespace(mode="generate", prompt="猫"),
        config=None,
        error="今日绘图次数已用完",
    )
    ai_drawing_jobs.execute(draw_job.id, draw_payload, drawing_err, session_factory=TenantSessionLocal)
    assert len(isolated_queue) == 1
    assert (int(channel.tenant_id), int(user_msg.id)) not in isolated_queue._items

    # D) 群功能 inactive_rank: 非法参数报错撤回，正常排行不撤回。
    isolated_queue.clear()
    room = Chatroom(
        tenant_id=channel.tenant_id, bot_id=channel.bot_id, channel_id=channel.id,
        external_id=conversation.external_id, name="测试群", is_active=True, management_status="enabled",
    )
    db.add(room)
    db.flush()
    save_state(room, "inactive_rank", enabled=True, config={"default_days": 30, "default_limit": 10})
    db.commit()
    dispatch_group_features(db, channel, {
        "conversation": {"chat_type": "group", "external_id": conversation.external_id},
        "message": {"message_type": "text", "content": "潜水排行 abc", "sender_id": "wxid_u"},
    }, conversation_id=conversation.id)
    assert len(isolated_queue) == 1
    dispatch_group_features(db, channel, {
        "conversation": {"chat_type": "group", "external_id": conversation.external_id},
        "message": {"message_type": "text", "content": "潜水排行", "sender_id": "wxid_u"},
    }, conversation_id=conversation.id)
    assert len(isolated_queue) == 1

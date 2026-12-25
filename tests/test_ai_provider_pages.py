"""AI 供应商 CRUD 通过真实登录与 CSRF，不接触实际供应商。"""

from urllib.parse import unquote
import json

from sqlalchemy import select
import pytest

from app.models.entities import AiProvider, Chatroom, TenantAiSetting
from app.services import ai_providers
from app.services.plugin_runtime.http_client import PluginHttpResponse
from app.services.security import decrypt_secret
from test_provider_node_pages import _login, provider_page_context  # noqa: F401


def _form(token, **overrides):
    return {"csrf_token": token, "name": "Example provider", "api_base": "https://models.example/v1",
        "api_key": "secret-example", "enabled": "on", "manual_models": "manual-one\nmanual-two", **overrides}


def test_four_protocol_checks_use_saved_connection_and_reject_stale_adoption(provider_page_context, monkeypatch):
    client, ids = provider_page_context
    token = _login(client, "admin")
    headers = {"Accept": "application/json"}
    created = client.post("/tenant/ai-providers/save", data=_form(token, protocol="chat_completions",
        headers="X-Account: private-header"), headers=headers).json()
    path = f"/tenant/ai-providers/{created['provider_id']}"
    original = created["connection"]["version"]
    requests = {}
    replies = {
        "/chat/completions": {"choices": [{"message": {"content": "ok"}}]},
        "/responses": {"output_text": "ok"},
        "/messages": {"content": [{"type": "text", "text": "ok"}]},
        "/models/fake:generateContent": {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
    }
    def request(_http, method, url, **kwargs):
        endpoint = url.removeprefix("https://models.example/v1")
        assert method == "POST" and kwargs["max_redirects"] == 0
        requests[endpoint] = kwargs
        return PluginHttpResponse(200, {}, json.dumps(replies[endpoint]).encode(), url)
    monkeypatch.setattr(ai_providers.PluginHttpClient, "request", request)
    for protocol, endpoint in zip(("chat_completions", "responses", "anthropic_messages", "gemini_generate_content"), replies):
        response = client.post(path + "/check", headers=headers, data={"csrf_token": token, "kind": "protocol",
            "model": "fake", "protocol": protocol, "version": original})
        assert response.status_code == 200 and response.json()["path"] == endpoint
        assert "private-header" not in response.text and "secret-example" not in response.text
    assert list(requests) == list(replies)
    for endpoint, field in (("/chat/completions", "messages"), ("/responses", "input"),
                            ("/messages", "messages"), ("/models/fake:generateContent", "contents")):
        request_data = requests[endpoint]
        assert field in request_data["json_body"]
        assert request_data["headers"]["x-account"] == "private-header"
    assert requests["/chat/completions"]["headers"]["Authorization"] == "Bearer secret-example"
    assert requests["/messages"]["headers"]["x-api-key"] == "secret-example"
    assert requests["/models/fake:generateContent"]["headers"]["x-goog-api-key"] == "secret-example"

    adopted = client.post(path + "/adopt-protocol", headers=headers, data={"csrf_token": token,
        "version": original, "protocol": "responses"}).json()
    assert adopted["ok"] and adopted["connection"]["version"] != original
    stale = client.post(path + "/adopt-protocol", headers=headers, data={"csrf_token": token,
        "version": original, "protocol": "anthropic_messages"}).json()
    assert stale["stale"]
    with ids["factory"]() as db:
        provider = db.get(AiProvider, created["provider_id"])
        assert decrypt_secret(provider.api_key_encrypted) == "secret-example"
        assert "private-header" not in provider.connection_json


def test_blank_template_follows_only_known_models_and_keeps_failed_refresh(provider_page_context, monkeypatch):
    client, ids = provider_page_context
    token = _login(client, "admin")
    headers = {"Accept": "application/json"}
    created = client.post("/tenant/ai-providers/save", headers=headers, data=_form(token,
        template="custom-openai", protocol="chat_completions", api_key="env:FIXTURE", manual_models="")).json()
    provider_id = created["provider_id"]
    assert not created["connection"]["ready"] and created["connection"]["key_env"] == "FIXTURE"
    monkeypatch.setenv(f"FULCRUM_AI_PROVIDER_KEY_{ids['alpha']}_FIXTURE", "tenant-only-value")
    catalog = {"data": [
        {"id": "known", "type": "chat", "context_length": 16000},
        {"id": "unclear"}, {"id": "emb", "type": "embedding"},
    ]}
    path = f"/tenant/ai-providers/{provider_id}"
    monkeypatch.setattr(ai_providers.PluginHttpClient, "request",
        lambda *args, **kwargs: PluginHttpResponse(200, {}, json.dumps(catalog).encode(), "https://models.example"))
    assert client.post(path + "/refresh", headers=headers, data={"csrf_token": token}).json()["ok"]
    with ids["factory"]() as db:
        provider = db.get(AiProvider, provider_id)
        assert ai_providers.available_models(provider) == ["known"]
        assert ai_providers.candidate_models(provider) == {"known", "unclear"}
        revision = provider.revision
    assert client.post(path + "/catalog-choices", headers=headers, data={"csrf_token": token, "revision": revision,
        "follow_source": "on", "selection_delta": '{"unclear":true}'}).json()["ok"]

    def unavailable(*args):
        raise ValueError("fixture refresh failure")
    monkeypatch.setattr(ai_providers, "fetch_models", unavailable)
    assert client.post(path + "/refresh", headers=headers, data={"csrf_token": token}).json()["updated"]
    page = client.get(f"/tenant/ai-providers?provider_id={provider_id}")
    assert "fixture refresh failure" in page.text and "tenant-only-value" not in page.text
    with ids["factory"]() as db:
        provider = db.get(AiProvider, provider_id)
        assert ai_providers.available_models(provider) == ["known"]
        assert ai_providers.model_directory(provider)[0]["unclear"]["requires_context"]


def test_provider_create_refresh_edit_and_delete(provider_page_context, monkeypatch):
    client, ids = provider_page_context
    token = _login(client, "admin")
    page = client.get("/tenant/ai-providers")
    assert "尚未配置供应商" in page.text and "/tenant/ai-providers/new" in page.text
    assert client.post("/tenant/ai-providers/save", data=_form(token, name="Another provider")).status_code == 303
    assert client.post("/tenant/ai-providers/save", data=_form(token)).status_code == 303
    with ids["factory"]() as db:
        provider = db.scalar(select(AiProvider).where(AiProvider.name == "Example provider"))
        provider_id = provider.id
        assert provider.tenant_id == ids["alpha"] and decrypt_secret(provider.api_key_encrypted) == "secret-example"
    page = client.get(f"/tenant/ai-providers/{provider_id}")
    assert page.status_code == 200 and "secret-example" not in page.text
    assert "已配置，留空保留现有密钥" in page.text
    calls = []
    monkeypatch.setattr(ai_providers, "fetch_models", lambda config: (calls.append(config) or ["fetched-model", "manual-one"]))
    result = client.post(f"/tenant/ai-providers/{provider_id}/refresh", data={"csrf_token": token})
    assert result.status_code == 303 and f"provider_id={provider_id}" in result.headers["location"]
    assert len(calls) == 1 and calls[0].api_key == "secret-example"
    assert "fetched-model" not in client.get("/tenant/ai-providers").text
    page = client.get(result.headers["location"])
    assert "fetched-model" in page.text and "手动 · 接口" in page.text and "secret-example" not in page.text
    assert page.text.count("<code>manual-one</code>") == 1
    result = client.post("/tenant/ai-providers/save", data=_form(token, provider_id=str(provider_id), name="Renamed", api_key=""))
    assert result.status_code == 303 and f"provider_id={provider_id}" in result.headers["location"]
    with ids["factory"]() as db:
        assert decrypt_secret(db.get(AiProvider, provider_id).api_key_encrypted) == "secret-example"
    assert client.post(f"/tenant/ai-providers/{provider_id}/delete", data={"csrf_token": token}).status_code == 303
    with ids["factory"]() as db:
        assert db.get(AiProvider, provider_id) is None


@pytest.mark.parametrize("role", ["operator", "readonly"])
def test_provider_mutations_require_admin(provider_page_context, role):
    client, _ids = provider_page_context
    admin_token = _login(client, "admin")
    assert client.post("/tenant/ai-providers/save", data=_form(admin_token)).status_code == 303
    token = _login(client, role)
    page = client.get("/tenant/ai-providers")
    assert page.status_code == 200 and "manual-one" in page.text
    for label in ("新增供应商", "编辑连接", "手动添加", "同步目录", "测试目录连接", "删除供应商"):
        assert label not in page.text
    assert client.get("/tenant/ai-providers/new").status_code == 403
    assert client.post("/tenant/ai-providers/save", data=_form(token)).status_code == 403
    for action in ("refresh", "delete", "check", "manual-models"):
        assert client.post(f"/tenant/ai-providers/1/{action}", data={"csrf_token": token, "revision": 1}).status_code == 403


def test_csrf_cross_tenant_and_invalid_input_never_expose_keys(provider_page_context):
    client, ids = provider_page_context
    token = _login(client, "admin")
    with ids["factory"]() as db:
        provider = AiProvider(tenant_id=ids["beta"], name="Foreign-private", api_base="https://foreign.example/v1", api_key_encrypted="hidden-ciphertext")
        db.add(provider)
        db.commit()
        foreign_id = provider.id
    assert client.post("/tenant/ai-providers/save", data=_form("bad-csrf")).status_code == 403
    for action in ("refresh", "delete", "check", "manual-models"):
        assert client.post(f"/tenant/ai-providers/{foreign_id}/{action}", data={"csrf_token": "bad-csrf", "revision": 1}).status_code == 403
        result = client.post(f"/tenant/ai-providers/{foreign_id}/{action}", data={"csrf_token": token, "revision": 1})
        assert result.status_code == 303 and "danger" in result.headers["location"]
    page = client.get(f"/tenant/ai-providers?provider_id={foreign_id}")
    assert "Foreign-private" not in page.text and "hidden-ciphertext" not in page.text
    result = client.post("/tenant/ai-providers/save", data=_form(token, provider_id=str(foreign_id)))
    assert result.status_code == 200 and "不属于当前租户" in result.text
    result = client.post("/tenant/ai-providers/save", data=_form(token, name="Kept name", api_base="invalid"))
    assert result.status_code == 200 and 'value="Kept name"' in result.text and "secret-example" not in result.text


def test_stale_refresh_rejects_result_after_connection_change(provider_page_context, monkeypatch):
    client, ids = provider_page_context
    token = _login(client, "admin")
    client.post("/tenant/ai-providers/save", data=_form(token))
    with ids["factory"]() as db:
        provider_id = db.scalar(select(AiProvider.id))

    def refresh(_config):
        with ids["factory"]() as db:
            provider = db.get(AiProvider, provider_id)
            provider.revision += 1
            provider.models_json = '["newer"]'
            db.commit()
        return ["stale"]

    monkeypatch.setattr(ai_providers, "fetch_models", refresh)
    response = client.post(f"/tenant/ai-providers/{provider_id}/refresh", data={"csrf_token": token})
    assert response.status_code == 303 and "danger" in response.headers["location"]
    with ids["factory"]() as db:
        assert db.get(AiProvider, provider_id).models_json == '["newer"]'


def test_manual_model_management_and_references(provider_page_context):
    client, ids = provider_page_context
    token = _login(client, "admin")
    result = client.post("/tenant/ai-providers/save", data=_form(token, manual_models=""))
    provider_id = int(result.headers["location"].split("provider_id=")[-1])
    with ids["factory"]() as db:
        provider = db.get(AiProvider, provider_id)
        provider.models_json = '["shared-id"]'
        setting = TenantAiSetting(tenant_id=ids["alpha"], provider_id=provider_id, model="unlisted-chat",
                                  vision_provider_id=provider_id, vision_model="shared-id")
        db.add(setting)
        ai_chat_state = '{"group_features":{"ai_chat":{"enabled":true,"config":{"model":"group-alias"}}}}'
        db.add(Chatroom(tenant_id=ids["alpha"], bot_id=ids["bot"], channel_id=ids["channel_id"],
                        external_id="settings-test@chatroom", extra_json=ai_chat_state))
        db.commit()
    path = f"/tenant/ai-providers/{provider_id}/manual-models"

    def submit(operation, revision, **data):
        return client.post(path, data={"csrf_token": token, "operation": operation, "revision": revision, **data})

    assert submit("add", 1, entry="custom\nshared-id\ncustom").status_code == 303
    response = submit("edit", 1, original="custom", entry="stale")
    assert response.status_code == 200 and "模型目录已改变" in response.text and 'value="stale"' in response.text
    assert "data-reopen" in response.text
    response = submit("edit", 2, original="custom", entry="invalid model")
    assert response.status_code == 200 and "不能包含空白" in response.text and 'value="invalid model"' in response.text
    assert submit("edit", 2, original="custom", entry="new-id").status_code == 303
    assert submit("remove", 3, original="shared-id").status_code == 303
    page = client.get(f"/tenant/ai-providers?provider_id={provider_id}")
    for value in ("shared-id", "new-id", "unlisted-chat", "group-alias", "目录外", "1 个群", "视觉"):
        assert value in page.text
    with ids["factory"]() as db:
        provider = db.get(AiProvider, provider_id)
        assert ai_providers.stored_models(provider.manual_models_json) == ["new-id"]
        assert ai_providers.stored_models(provider.models_json) == ["shared-id"]
        assert db.scalar(select(TenantAiSetting.model).where(TenantAiSetting.tenant_id == ids["alpha"])) == "unlisted-chat"
    stale = client.post("/tenant/ai-providers/save", data=_form(token, provider_id=provider_id, revision=1))
    assert stale.status_code == 200 and "供应商配置已改变" in stale.text
    refused = client.post(f"/tenant/ai-providers/{provider_id}/delete", data={"csrf_token": token})
    assert "供应商仍被" in unquote(refused.headers["location"])


def test_saved_connection_and_text_checks_are_distinct(provider_page_context, monkeypatch):
    client, ids = provider_page_context
    token = _login(client, "admin")
    result = client.post("/tenant/ai-providers/save", data=_form(token))
    provider_id = int(result.headers["location"].split("provider_id=")[-1])
    responses = iter([
        (200, b'{"data": [{"id": "unsynced"}]}'),
        (401, b'{"error": "sensitive-upstream"}'),
        (200, b'{"choices": [{"message": {"content": "secret-example"}}], "usage": {"total_tokens": 7}}'),
    ])
    calls = []

    def request(_http, method, url, **kwargs):
        calls.append((method, url, kwargs))
        status, body = next(responses)
        return PluginHttpResponse(status, {}, body, url)

    monkeypatch.setattr(ai_providers.PluginHttpClient, "request", request)
    path = f"/tenant/ai-providers/{provider_id}/check"
    headers = {"accept": "application/json"}
    first = client.post(path, headers=headers, data={"csrf_token": token})
    assert first.status_code == 200 and "返回 1 个有效模型" in first.json()["message"]
    assert "unsynced" not in client.get(f"/tenant/ai-providers?provider_id={provider_id}").text
    denied = client.post(path, headers=headers, data={"csrf_token": token})
    assert denied.status_code == 400 and "HTTP 401" in denied.text and "sensitive-upstream" not in denied.text
    chat = client.post(path, headers=headers, data={"csrf_token": token, "kind": "chat", "model": "unlisted"})
    assert chat.status_code == 200 and "7 tokens" in chat.json()["message"] and "secret-example" not in chat.text
    assert [(method, url.rsplit("/", 1)[-1]) for method, url, _ in calls] == [
        ("GET", "models"), ("GET", "models"), ("POST", "completions"),
    ]
    assert all(options["max_redirects"] == 0 for _, _, options in calls)
    assert calls[-1][2]["json_body"]["model"] == "unlisted"
    with ids["factory"]() as db:
        assert db.get(AiProvider, provider_id).revision == 1

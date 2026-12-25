"""模型选择器的键盘选择、手填保存和供应商目录的浏览交互。"""

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import select

expect = pytest.importorskip("playwright.sync_api").expect

from app.models.entities import AiProvider, Chatroom, TenantAiSetting
from app.services import ai_providers
from app.services.group_features.ai_chat import get_override
from app.services.plugin_runtime.http_client import PluginHttpResponse
from test_ai_vision_settings import vision_page, _form  # noqa: F401
from test_provider_node_pages import _login, provider_page_context  # noqa: F401
from test_select_layout import browser  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


def _serve(route, client):
    url = urlsplit(route.request.url)
    if url.path.startswith("/static/"):
        asset = ROOT / "app" / url.path.lstrip("/")
        if asset.is_file():
            route.fulfill(path=str(asset))
            return
    response = client.request(route.request.method, url.path + ("?" + url.query if url.query else ""),
        content=route.request.post_data,
        headers={name: value for name, value in route.request.headers.items() if name in {"accept", "content-type", "x-requested-with", "x-csrf-token"}},
        follow_redirects=True)
    route.fulfill(status=response.status_code, body=response.content,
        headers={name: value for name, value in response.headers.items() if name in {"content-type", "location"}})


def test_picker_keyboard_manual_alias_save_and_responsive_pages(vision_page, browser):
    client, ids = vision_page
    token = _login(client, "admin")
    client.post("/tenant/ai", data=_form(token, ids))
    with ids["factory"]() as db:
        provider = db.get(AiProvider, ids["vision"])
        provider.manual_models_json = '["vision-model","manual-image"]'
        provider.api_base = "https://example.test/" + "very-long-segment" * 12
        provider.name = "A long provider " * 5
        db.commit()
    context = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    context.route("http://fulcrum.test/**", lambda route: _serve(route, client))
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto("http://fulcrum.test/tenant/ai")
        picker = page.locator("[data-ai-model-picker]").first
        model = picker.locator("[data-ai-model]")
        assert model.input_value() == "chat"
        trigger = picker.locator(".ui-select-trigger")
        trigger.focus()
        trigger.press("Enter")
        option = picker.get_by_role("option", name="A long provider", exact=False)
        option.click()
        expect(model).to_have_value("")
        assert picker.locator("datalist option").evaluate_all("nodes => nodes.map(node => node.value)") == ["manual-image", "vision-model"]
        model.fill("VISION")
        picker.get_by_role("option", name="vision-model", exact=True).click()
        expect(model).to_have_value("vision-model")
        model.fill("unlisted-alias")
        with page.expect_navigation():
            page.get_by_role("button", name="保存", exact=True).click()
        with ids["factory"]() as db:
            setting = db.scalar(select(TenantAiSetting))
            assert setting.provider_id == ids["vision"] and setting.model == "unlisted-alias"
            provider = db.get(AiProvider, ids["vision"])
            provider.models_json = json.dumps([f"catalog-{index:02d}" for index in range(18)] + ["model-" + "x" * 94])
            db.commit()

        page.goto("http://fulcrum.test/tenant/ai-providers")
        rail = page.locator(".ai-provider-rail")
        vision_link = rail.get_by_role("link", name="A long provider", exact=False)
        vision_link.press("Enter")
        expect(vision_link).to_have_attribute("aria-current", "true")
        catalog = page.locator("[data-provider-catalog]")
        search = catalog.get_by_role("searchbox", name="搜索模型")
        search.fill("CATALOG-17")
        expect(catalog.locator("li[data-check-key]:visible .ai-provider-model-copy")).to_have_text("catalog-17 接口", use_inner_text=True)
        expect(catalog.locator("[data-provider-model-count]")).to_have_text("匹配 1 / 23")
        search.fill("absent-model")
        expect(catalog.get_by_text("未找到匹配的模型。")).to_be_visible()
        search.fill("")
        expect(catalog.locator("li[data-check-key]:visible")).to_have_count(23)
        expect(catalog.locator("[data-provider-model-count]")).to_have_text("23 个模型")
        delete = page.get_by_role("button", name="删除服务商 A long provider", exact=False).filter(visible=True)
        delete.click()
        dialog = page.get_by_role("dialog")
        expect(dialog).to_be_visible()
        page.keyboard.press("Escape")
        expect(dialog).to_be_hidden()
        expect(delete).to_be_focused()

        selected_path = f"/tenant/ai-providers?provider_id={ids['vision']}"
        for path in ("/tenant/ai", selected_path, f"/tenant/ai-providers/{ids['vision']}"):
            page.goto("http://fulcrum.test" + path)
            for width, height in ((1440, 900), (1024, 768), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"), (path, width)

        page.goto("http://fulcrum.test" + selected_path)
        expect(rail).to_be_hidden()
        provider_picker = page.locator(".ai-provider-picker")
        provider_picker.get_by_label("供应商").select_option(label="chat")
        expect(page.locator("#ai-provider-title")).to_have_text("chat")
        expect(page.get_by_text("暂无模型。", exact=False)).to_be_visible()
        heading = page.locator(".ai-provider-heading")
        assert heading.locator("h2").bounding_box()["x"] > heading.locator(".ai-provider-symbol").bounding_box()["x"]
        assert not errors
    finally:
        context.close()


def test_provider_preset_tests_and_manual_model_editor(provider_page_context, browser, monkeypatch):
    client, _ids = provider_page_context
    _login(client, "admin")
    model_requests = []

    def request(_http, method, url, **kwargs):
        if method == "POST":
            model_requests.append(kwargs["headers"])
        status, payload = (200, {"data": [{"id": "remote-model", "type": "chat", "context_length": 32000}]}) if method == "GET" else (
            200, {"choices": [{"message": {"content": "ok"}}], "usage": {"total_tokens": 5}},
        )
        return PluginHttpResponse(status, {}, json.dumps(payload).encode(), url)

    monkeypatch.setattr(ai_providers.PluginHttpClient, "request", request)
    context = browser.new_context(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
    context.route("http://fulcrum.test/**", lambda route: _serve(route, client))
    page = context.new_page()
    page.set_default_timeout(8000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto("http://fulcrum.test/tenant/ai-providers")
        page.get_by_role("link", name="添加服务商").click()
        chooser = page.get_by_role("dialog", name="添加服务商")
        chooser.get_by_role("searchbox").fill("deepseek")
        chooser.get_by_role("button", name="DeepSeek", exact=False).click()
        expect(page.locator('[data-inline-connection] input[name="api_base"]')).to_have_value("https://api.deepseek.com")
        key = page.locator('[data-inline-connection] input[name="api_key"]')
        expect(key).to_be_focused()
        key.fill("fixture-secret")
        key.press("Enter")
        expect(page.locator("#ai-provider-title")).to_have_text("DeepSeek")
        expect(page.locator("[data-catalog-source]")).to_contain_text("服务商的列表")
        assert "fixture-secret" not in page.content()

        page.get_by_role("button", name="测试目录连接").click()
        expect(page.locator("#provider-connection-result")).to_contain_text("返回 1 个有效模型")
        with page.expect_navigation(wait_until="domcontentloaded"):
            page.get_by_role("button", name="同步目录", exact=False).click()
        expect(page.locator("#ai-provider-model-list")).to_contain_text("remote-model")

        add = page.get_by_role("button", name="手动添加")
        add.press("Enter")
        dialog = page.get_by_role("dialog", name="添加手动模型")
        entry = dialog.get_by_label("模型 ID（每行一个，可批量添加）")
        expect(entry).to_be_focused()
        entry.fill("manual-1\nmanual-2")
        dialog.get_by_role("button", name="添加", exact=True).click()
        page.locator("[data-provider-filter]").select_option("manual", force=True)
        expect(page.locator("[data-provider-model-count]")).to_have_text("匹配 2 / 3")
        page.get_by_role("button", name="编辑 manual-1", exact=True).click()
        editor = page.get_by_role("dialog", name="编辑手动模型")
        editor.get_by_label("模型 ID", exact=True).fill("bad id")
        editor.get_by_role("button", name="保存", exact=True).click()
        expect(editor.get_by_role("alert")).to_contain_text("不能包含空白")
        expect(editor.get_by_label("模型 ID", exact=True)).to_have_value("bad id")
        editor.get_by_label("模型 ID", exact=True).fill("renamed-model")
        editor.get_by_role("button", name="保存", exact=True).click()
        expect(page.get_by_role("button", name="编辑 renamed-model", exact=True)).to_be_visible()
        page.get_by_role("button", name="设置 renamed-model", exact=True).click()
        settings = page.get_by_role("dialog", name="模型设置")
        settings.get_by_label("上下文窗口").fill("16000")
        settings.get_by_text("高级", exact=True).click()
        for name, value in (("X-Keep", "secret-keep"), ("X-Update", "secret-before"), ("X-Remove", "secret-remove")):
            settings.get_by_role("button", name="添加请求头").click()
            settings.get_by_label("请求头名称").last.fill(name)
            settings.get_by_label("请求头值").last.fill(value)
        with page.expect_navigation(wait_until="domcontentloaded"):
            settings.get_by_role("button", name="保存", exact=True).click()

        page.get_by_role("button", name="设置 renamed-model", exact=True).click()
        settings.get_by_text("高级", exact=True).click()
        expect(settings.get_by_label("x-keep 请求头值")).to_have_value("")
        assert "secret-keep" not in page.content()
        settings.get_by_label("x-update 请求头值").fill("secret-after")
        settings.get_by_role("button", name="移除请求头 x-remove").click()
        with page.expect_navigation(wait_until="domcontentloaded"):
            settings.get_by_role("button", name="保存", exact=True).click()
        page.get_by_role("switch", name="启用 renamed-model", exact=True).click()
        page.get_by_role("button", name="测试 renamed-model", exact=True).click()
        expect(page.get_by_text("模型已返回文本", exact=False)).to_contain_text("5 tokens")
        headers = {name.lower(): value for name, value in model_requests[-1].items()}
        assert headers["x-keep"] == "secret-keep"
        assert headers["x-update"] == "secret-after"
        assert "x-remove" not in headers

        page.get_by_role("button", name="移除 renamed-model", exact=True).click()
        page.get_by_role("dialog").get_by_role("button", name="移除", exact=True).click()
        expect(page.locator("#ai-provider-model-list")).not_to_contain_text("renamed-model")
        expect(page.locator("#ai-provider-model-list")).to_contain_text("remote-model")
        assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
        assert not errors
    finally:
        context.close()


def test_protocol_adoption_and_batch_cancel(provider_page_context, browser):
    client, ids = provider_page_context
    token = _login(client, "admin")
    response = client.post("/tenant/ai-providers/save", data={"csrf_token": token, "name": "Probe fixture",
        "api_base": "https://probe.example/v1", "api_key": "fixture", "enabled": "on",
        "manual_models": "\n".join(f"probe-{index:02}" for index in range(24))})
    assert response.status_code == 303
    with ids["factory"]() as db:
        provider_id = db.scalar(select(AiProvider.id))

    context = browser.new_context(viewport={"width": 1024, "height": 768}, reduced_motion="reduce")
    context.route("http://fulcrum.test/**", lambda route: _serve(route, client))
    # Track what the browser dispatched before cancellation, without making any provider calls.
    context.add_init_script("""
      window.probes = [];
      const forward = window.fetch.bind(window);
      window.fetch = (url, init) => {
        if (!String(url).endsWith('/check')) return forward(url, init);
        const kind = init.body.get('kind');
        const protocol = init.body.get('protocol');
        window.probes.push([kind, protocol, init.body.get('model')]);
        if (kind === 'protocol') {
          const ok = protocol === 'anthropic_messages';
          return Promise.resolve(new Response(JSON.stringify({
            ok, message: ok ? '模型已返回文本 · 12 ms' : 'HTTP 404 · 接口或模型不存在',
            path: ok ? '/messages' : '/test', attempted: true, snippet: ok ? '' : 'Fixture rejection',
          }), {status: ok ? 200 : 400, headers: {'content-type': 'application/json'}}));
        }
        return new Promise((resolve, reject) => init.signal.addEventListener('abort', () => reject(init.signal.reason), {once: true}));
      };
    """)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    try:
        page.goto(f"http://fulcrum.test/tenant/ai-providers?provider_id={provider_id}")
        page.get_by_role("button", name="检测协议", exact=True).click()
        expect(page.locator("[data-protocol-status]")).to_contain_text("1 种协议可用")
        assert page.evaluate("window.probes.length") == 4
        page.get_by_role("button", name="用这个", exact=True).click()
        expect(page.locator('[data-protocol-result="anthropic_messages"] [data-protocol-current]')).to_be_visible()
        expect(page.get_by_role("combobox", name="接口格式", exact=True)).to_have_value("anthropic_messages")

        batch = page.get_by_role("button", name="检测全部", exact=True)
        batch.click()
        confirm = page.get_by_role("dialog")
        expect(confirm).to_contain_text("24 个模型")
        page.keyboard.press("Escape")
        expect(batch).to_be_focused()
        assert page.evaluate("window.probes.length") == 4
        batch.click()
        confirm.get_by_role("button", name="开始检测").click()
        expect(page.locator('button[aria-busy=true]').filter(has_text="取消检测")).to_have_count(5)
        page.locator("[data-provider-batch]").click()
        expect(page.locator("[data-provider-batch-status]")).to_contain_text("已取消")
        expect(page.locator('[data-state="unknown"]')).to_have_count(4)
        assert page.evaluate("window.probes.filter(record => record[0] === 'chat').length") == 4
        assert not errors
    finally:
        context.close()


@pytest.fixture
def picker_page(browser):
    """共享模板的轻量浏览器夹具，只使用合成目录和本地脚本，不连接供应商。"""

    pages = []

    def create(size=(1440, 900), models=None):
        catalog = [
            {"id": 1, "name": "Example provider", "enabled": True,
             "models": models if models is not None else [f"model-{index:03d}" for index in range(300)]},
            {"id": 2, "name": "Other provider", "enabled": True, "models": ["other-model"]},
            {"id": 3, "name": "Empty catalog", "enabled": True, "models": []},
        ]
        environment = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=select_autoescape())
        macro = environment.get_template("_ai_model_picker.html").module.model_picker
        fragment = macro(catalog, "provider_id", "model", 1, "model-299", "对话")
        fragment += macro(catalog, "vision_provider_id", "vision_model", 2, "other-model", "视觉")
        css = (ROOT / "app/static/css/style.css").read_text(encoding="utf-8")
        page = browser.new_page(viewport={"width": size[0], "height": size[1]}, reduced_motion="reduce")
        pages.append(page)
        page.set_default_timeout(8000)
        page.set_content(f'<meta charset="utf-8"><style>{css}</style><main style="max-width:900px;margin:24px auto;padding:16px"><form class="form-grid">{fragment}<button type="reset">重置</button><button type="submit">保存</button></form></main>')
        for name in ("select.js", "config-suggestions.js", "ai-models.js"):
            page.add_script_tag(path=str(ROOT / "app/static/js" / name))
        page.locator("form").evaluate("form => form.addEventListener('submit', event => {event.preventDefault(); window.savedValues = Array.from(new FormData(form));})")
        return page

    yield create
    for page in pages:
        page.close()


@pytest.mark.parametrize("size", [(1440, 900), (1024, 768), (390, 844)])
def test_large_model_catalog_search_and_keyboard_selection(picker_page, size):
    page = picker_page(size)
    picker = page.locator("[data-ai-model-picker]").first
    model = page.get_by_role("combobox", name="对话模型", exact=True)
    panel = picker.locator(".config-suggestions-panel")
    model.click()
    assert model.get_attribute("list") is None
    assert panel.get_by_role("option").count() == 12
    assert panel.get_by_role("option").first.inner_text() == "model-299"
    assert "300" in panel.inner_text()
    box = panel.bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= size[0] and box["height"] <= 280
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
    position = page.evaluate("scrollY")
    model.fill("MoDeL 278")
    assert panel.get_by_role("option").count() == 1
    model.press("ArrowDown")
    model.press("Enter")
    expect(model).to_have_value("model-278")
    expect(panel).to_be_hidden()
    assert page.evaluate("scrollY") == position
    assert page.locator('[name="vision_model"]').input_value() == "other-model"
    page.get_by_role("button", name="保存", exact=True).click()
    assert page.evaluate("savedValues.filter(([name]) => name === 'model')") == [["model", "model-278"]]


def test_manual_models_provider_change_reset_and_empty_catalog(picker_page):
    page = picker_page()
    model = page.get_by_role("combobox", name="对话模型", exact=True)
    picker = page.locator("[data-ai-model-picker]").first
    panel = picker.locator(".config-suggestions-panel")
    model.fill("model-custom")
    assert panel.get_by_role("option").count() == 0
    assert "可直接使用" in panel.inner_text()
    model.press("Escape")
    expect(panel).to_be_hidden()
    expect(model).to_have_value("model-custom")
    model.fill("model-")
    model.press("Enter")
    expect(model).to_have_value("model-")
    assert page.evaluate("window.savedValues === undefined")
    model.press("Tab")
    expect(model).to_have_value("model-")
    picker.locator("[data-ai-provider]").select_option("2", force=True)
    expect(model).to_have_value("")
    model.click()
    expect(panel.get_by_role("option")).to_have_text(["other-model"])
    panel.get_by_role("option", name="other-model", exact=True).click()
    expect(model).to_have_value("other-model")
    picker.locator("[data-ai-provider]").select_option("3", force=True)
    model.fill("private-alias")
    assert panel.get_by_role("option").count() == 0
    page.get_by_role("button", name="保存", exact=True).click()
    assert page.evaluate("savedValues.filter(([name]) => name === 'model')") == [["model", "private-alias"]]
    page.get_by_role("button", name="重置", exact=True).click()
    expect(model).to_have_value("model-299")
    model.click()
    expect(panel.get_by_role("option").first).to_have_text("model-299")
    assert panel.get_by_role("option").count() == 12


def test_model_suggestions_escape_untrusted_ids_and_preserve_composition(picker_page):
    unusual = "<img/src=x/onerror=alert(1)>"
    long_model = "model-" + "x" * 94
    page = picker_page(size=(390, 844), models=[unusual, long_model])
    model = page.get_by_role("combobox", name="对话模型", exact=True)
    panel = page.locator("[data-ai-model-picker]").first.locator(".config-suggestions-panel")
    model.fill("onerror")
    panel.get_by_role("option", name=unusual, exact=True).click()
    assert model.input_value() == unusual and page.locator("img").count() == 0
    model.fill("model-")
    assert model.evaluate("input => {const event = new KeyboardEvent('keydown', {key:'Enter', isComposing:true, bubbles:true, cancelable:true}); input.dispatchEvent(event); return event.defaultPrevented;}") is False
    expect(panel).to_be_visible()
    panel.get_by_role("option", name=long_model, exact=True).click()
    expect(model).to_have_value(long_model)
    assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
    model.evaluate("input => {input.readOnly = true}")
    model.click()
    expect(panel).to_be_hidden()


def test_group_picker_saves_reference_without_credentials(vision_page, browser):
    client, ids = vision_page
    token = _login(client, "admin")
    client.post("/tenant/ai", data=_form(token, ids))
    with ids["factory"]() as db:
        room = Chatroom(tenant_id=ids["alpha"], bot_id=ids["bot"], channel_id=ids["channel_id"],
            name="Model selection test", external_id="model-test@chatroom", is_active=True)
        db.add(room)
        db.commit()
        room_id = room.id
    context = browser.new_context(viewport={"width": 1440, "height": 900}, reduced_motion="reduce")
    context.route("http://fulcrum.test/**", lambda route: _serve(route, client))
    page = context.new_page()
    try:
        page.goto(f"http://fulcrum.test/channels/{ids['channel_id']}/chatrooms/{room_id}?tab=features")
        card = page.locator('[data-gf-key="ai_chat"]')
        card.locator("[data-gf-toggle]").click()
        card.locator("[data-ai-provider]").select_option(str(ids["vision"]), force=True)
        card.locator("[data-ai-model]").fill("group-alias")
        with page.expect_response(lambda response: response.request.method == "POST" and response.url.endswith("/features/ai_chat")) as saved:
            card.locator('.gf-foot button[type="submit"]').click()
        assert saved.value.status == 200 and saved.value.json()["ok"]
        with ids["factory"]() as db:
            room = db.get(Chatroom, room_id)
            assert get_override(room).provider_id == ids["vision"] and get_override(room).model == "group-alias"
            assert "api_key" not in room.extra_json and "visual-secret" not in room.extra_json
        for width, height in ((1440, 900), (1024, 768), (390, 844)):
            page.set_viewport_size({"width": width, "height": height})
            assert page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
        page.reload()
        expect(card.locator("[data-ai-model]")).to_have_value("group-alias")
    finally:
        context.close()

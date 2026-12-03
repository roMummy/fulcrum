"""在真实 Chromium 浏览器中验证 Glisse Liquid Glass 引擎、双主题切换与多视口无溢出。"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import pytest

from tests.test_group_plugin_settings import group_settings_context  # noqa: F401
from tests.test_provider_node_pages import _login, provider_page_context  # noqa: F401

playwright = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def browser():
    """优先复用本机 Chromium/Chrome，避免重复下载浏览器二进制。"""

    executable = next(
        (
            path
            for path in (
                Path("/usr/bin/google-chrome"),
                Path("/usr/bin/chromium"),
                Path("/usr/bin/chromium-browser"),
            )
            if path.exists()
        ),
        None,
    )
    with playwright.sync_playwright() as runtime:
        try:
            instance = runtime.chromium.launch(
                headless=True,
                **({"executable_path": str(executable)} if executable else {}),
            )
        except playwright.Error as exc:
            pytest.skip(f"没有可用的浏览器：{exc}")
        yield instance
        instance.close()


def _serve_route(route, html_by_path: dict[str, str]):
    """拦截虚拟域名请求：静态资源直接读源码目录，HTML 返回测试客户端渲染结果，POST 模拟自动保存。"""

    parsed = urlsplit(route.request.url)
    path = parsed.path
    full_path = f"{path}?{parsed.query}" if parsed.query else path
    if route.request.method == "POST":
        route.fulfill(
            status=200,
            content_type="application/json; charset=utf-8",
            body='{"ok": true, "notice": "已保存"}',
        )
        return
    if path.startswith("/static/"):
        asset = ROOT / "app" / path.lstrip("/")
        if asset.is_file():
            route.fulfill(path=str(asset))
            return
    html = html_by_path.get(full_path) or html_by_path.get(path)
    if html is not None:
        route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html)
        return
    route.fulfill(status=404, content_type="text/plain", body="not found")


@pytest.mark.parametrize("size", [(1440, 900), (1024, 768), (390, 844)])
def test_glisse_engine_renders_refraction_rims_theme_toggle_and_zero_overflow(
    provider_page_context, browser, size
) -> None:
    """验证官网、登录与租户总览页在三档视口及深浅主题下均无报错、无横向溢出且光学引擎生效。"""

    client, _ids = provider_page_context
    home_html = client.get("/").text
    login_html = client.get("/login").text
    _login(client, "admin")
    dashboard_html = client.get("/dashboard").text

    html_map = {
        "/": home_html,
        "/login": login_html,
        "/dashboard": dashboard_html,
    }

    context = browser.new_context(viewport={"width": size[0], "height": size[1]})
    context.route("http://fulcrum.test/**", lambda route: _serve_route(route, html_map))
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)

    try:
        for path in ("/", "/login", "/dashboard"):
            page.goto(f"http://fulcrum.test{path}", wait_until="networkidle")
            page.wait_for_timeout(180)

            # 1. 背景层、开源页脚与无横向溢出校验
            metrics = page.evaluate(
                """() => ({
                    scrollWidth: document.documentElement.scrollWidth,
                    clientWidth: document.documentElement.clientWidth,
                    hasBackdrop: !!document.querySelector('.lg-ambient-backdrop[data-glisse-backdrop]'),
                    svgFilters: document.querySelectorAll('#lg-svg-filters filter').length,
                    rimmedCount: document.querySelectorAll('.lg-glass[data-rim]').length,
                    hasGithubLink: !!document.querySelector('footer a[href="https://github.com/liu-x-x-lab/fulcrum"]'),
                    hasVersionBadge: !!document.querySelector('footer .project-version-badge'),
                    footerText: document.querySelector('footer')?.innerText || '',
                })"""
            )
            assert metrics["hasBackdrop"] is True
            assert metrics["scrollWidth"] <= metrics["clientWidth"] + 1, f"{path} @ {size}: {metrics}"
            assert metrics["rimmedCount"] >= 1, f"{path} @ {size} 未绘制玻璃高光边缘"
            assert metrics["svgFilters"] >= 1, f"{path} @ {size} 未生成 Chromium Snell 折射滤镜"
            assert metrics["hasGithubLink"] is True, f"{path} @ {size} 缺少 GitHub 仓库页脚链接"
            assert metrics["hasVersionBadge"] is True, f"{path} @ {size} 缺少版本信息徽标"
            assert "Apache-2.0" in metrics["footerText"], f"{path} @ {size} 缺少开源协议说明"

        # 2. 在控制台验证深浅主题切换、本地持久化与 theme-color 同步
        toggle = page.locator("[data-theme-toggle]").first
        assert toggle.is_visible()
        toggle.click()
        page.wait_for_timeout(80)
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
        assert page.evaluate("localStorage.getItem('fulcrum-theme')") == "dark"
        assert page.locator('meta[name="theme-color"]').get_attribute("content") == "#0c101b"

        # 深色模式下仍满足无横向溢出
        dark_overflow = page.evaluate("document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1")
        assert dark_overflow is True

        # 切回浅色模式
        toggle.click()
        page.wait_for_timeout(80)
        assert page.evaluate("document.documentElement.dataset.theme") == "light"
        assert page.evaluate("localStorage.getItem('fulcrum-theme')") == "light"
        assert page.locator('meta[name="theme-color"]').get_attribute("content") == "#eef2fa"

        assert errors == [], f"浏览器控制台出现异常: {errors}"
    finally:
        context.close()


@pytest.mark.parametrize("size", [(1440, 900), (1024, 768)])
def test_group_detail_workbench_right_panel_and_glisse_switches(
    group_settings_context, browser, size
) -> None:
    """回归验证群详情主从分栏右侧面板完整可见，且 Glisse 液态玻璃开关与复选框生效。"""

    client, ids = group_settings_context
    login_html = client.get("/login").text
    _login(client, "operator")
    base_path = f"/channels/{ids['channel_id']}/chatrooms/{ids['room']}"
    features_html = client.get(f"{base_path}?tab=features").text
    plugins_html = client.get(f"{base_path}?tab=plugins").text

    html_map = {
        "/login": login_html,
        f"{base_path}?tab=features": features_html,
        f"{base_path}?tab=plugins": plugins_html,
    }

    context = browser.new_context(viewport={"width": size[0], "height": size[1]})
    context.route("http://fulcrum.test/**", lambda route: _serve_route(route, html_map))
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)

    try:
        # 1. 验证群详情「群功能」主从工作台右侧面板可见且位于左栏右侧
        page.goto(f"http://fulcrum.test{base_path}?tab=features", wait_until="networkidle")
        page.wait_for_timeout(180)

        active_card = page.locator(".gf-workbench > .gf-card.is-open").first
        assert active_card.count() == 1
        card_backdrop = active_card.evaluate("el => getComputedStyle(el).backdropFilter")
        assert card_backdrop in ("none", ""), f"左栏卡片启用了 backdrop-filter 会截断右侧面板: {card_backdrop}"

        rail_box = active_card.bounding_box()
        panel = active_card.locator("> .gf-collapse")
        assert panel.is_visible(), "群详情主从工作台右侧详情面板不可见"
        panel_box = panel.bounding_box()
        assert rail_box is not None and panel_box is not None
        assert panel_box["x"] >= rail_box["x"] + rail_box["width"] + 10, f"右栏未落在左栏右侧: {rail_box} vs {panel_box}"
        assert panel_box["width"] >= 420, f"右栏宽度异常塌陷: {panel_box}"
        assert panel_box["height"] >= 120, f"右栏高度异常塌陷: {panel_box}"

        # 切换到第二个功能项，右侧面板应同步切换且保持完整宽度
        second_card = page.locator(".gf-workbench > .gf-card.has-panel").nth(1)
        if second_card.count() == 1:
            second_card.locator("[data-gf-toggle-title]").click()
            page.wait_for_timeout(120)
            second_panel = second_card.locator("> .gf-collapse")
            assert second_panel.is_visible()
            second_box = second_panel.bounding_box()
            assert second_box is not None and second_box["width"] >= 420

        # 2. 验证 Glisse 液态玻璃开关结构、点击抬升与水平拖拽切换
        switches = page.locator(".ui-switch")
        assert switches.count() >= 2
        switch_info = page.evaluate(
            """() => Array.from(document.querySelectorAll('.ui-switch')).map(el => ({
                enhanced: el.hasAttribute('data-lg-switch'),
                hasFill: !!el.querySelector('.ui-switch-fill'),
                hasThumb: !!el.querySelector('.lg-switch-thumb'),
                hasFace: !!el.querySelector('.lg-thumb-face'),
                width: Math.round(el.getBoundingClientRect().width),
                height: Math.round(el.getBoundingClientRect().height),
                isSmall: el.classList.contains('ui-switch-small'),
            }))"""
        )
        assert all(item["enhanced"] and item["hasFill"] and item["hasThumb"] and item["hasFace"] for item in switch_info)
        for item in switch_info:
            if item["width"] == 0:
                continue
            if item["isSmall"]:
                assert item["width"] == 48 and item["height"] == 22, item
            else:
                assert item["width"] == 60 and item["height"] == 26, item

        first_switch = page.locator(".gf-workbench > .gf-card .ui-switch").first
        first_input = first_switch.locator('input[type="checkbox"]')
        before_checked = first_input.is_checked()
        sw_box = first_switch.bounding_box()
        assert sw_box is not None
        mid_y = sw_box["y"] + sw_box["height"] / 2

        # 按住开关应抬升出液态玻璃透镜（--lg-lift > 0.2）
        page.mouse.move(sw_box["x"] + sw_box["width"] / 2, mid_y)
        page.mouse.down()
        page.wait_for_function(
            """() => {
                const el = document.querySelector('.gf-workbench > .gf-card .ui-switch');
                return el && parseFloat(el.style.getPropertyValue('--lg-lift') || '0') > 0.2;
            }""",
            timeout=1500,
        )
        page.mouse.up()
        assert first_input.is_checked() != before_checked
        expected_on = first_input.is_checked()
        page.wait_for_function(
            """expected => {
                const el = document.querySelector('.gf-workbench > .gf-card .ui-switch');
                if (!el) return false;
                const pos = parseFloat(el.style.getPropertyValue('--lg-pos') || '0');
                return expected ? pos > 0.85 : pos < 0.15;
            }""",
            arg=expected_on,
            timeout=1500,
        )

        # 验证水平拖拽切换仅触发一次 change，不被 trailing click 翻转回去
        drag_target_checked = not first_input.is_checked()
        first_input.evaluate(
            """el => {
                window.__lgDragChanges = 0;
                el.addEventListener('change', () => { window.__lgDragChanges += 1; });
            }"""
        )
        start_x = sw_box["x"] + (10 if drag_target_checked else sw_box["width"] - 10)
        end_x = sw_box["x"] + (sw_box["width"] - 6 if drag_target_checked else 6)
        page.mouse.move(start_x, mid_y)
        page.mouse.down()
        page.mouse.move(end_x, mid_y, steps=6)
        page.mouse.up()
        page.wait_for_timeout(260)
        assert first_input.is_checked() == drag_target_checked
        assert page.evaluate("window.__lgDragChanges") == 1

        # 3. 验证群详情「插件」主从工作台右侧面板同样完整可见
        page.goto(f"http://fulcrum.test{base_path}?tab=plugins", wait_until="networkidle")
        page.wait_for_timeout(160)
        plugin_panel = page.locator(".gf-workbench > .gf-card.is-open > .gf-collapse").first
        assert plugin_panel.is_visible()
        plugin_box = plugin_panel.bounding_box()
        assert plugin_box is not None and plugin_box["width"] >= 420 and plugin_box["height"] >= 120

        # 4. 验证登录页标准复选框已覆盖 Glisse 样式且未被 .form-grid input 覆写
        page.goto("http://fulcrum.test/login", wait_until="networkidle")
        page.wait_for_timeout(100)
        cb_style = page.locator('input[name="remember_me"]').evaluate(
            """el => {
                const s = getComputedStyle(el);
                const r = el.getBoundingClientRect();
                return {
                    appearance: s.appearance || s.webkitAppearance,
                    radius: s.borderRadius,
                    width: Math.round(r.width),
                    height: Math.round(r.height),
                };
            }"""
        )
        assert cb_style["appearance"] == "none", cb_style
        assert cb_style["radius"] == "6px", cb_style
        assert 17 <= cb_style["width"] <= 20 and 17 <= cb_style["height"] <= 20, cb_style

        assert errors == [], f"浏览器控制台出现异常: {errors}"
    finally:
        context.close()

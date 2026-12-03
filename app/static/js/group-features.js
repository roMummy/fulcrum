/* 功能卡片(群详情「群功能」「插件」主从工作台与插件详情页共用):
 * - 开关、单选框的"点击即保存"由 switches.js 处理(data-autosave-*);这里同步卡片明暗、标题徽标与依赖项显隐;
 * - 在 [data-gf-workbench] 容器内:桌面(>=1024px)采用主从分栏(左栏等高清单 + 右栏专注面板，互斥单选，默认选中首项)，
 *   窄屏(<1024px)平滑退化为单列互斥手风琴;选中状态按页面与工作台记住，刷新后自动恢复;
 * - 非工作台页(如插件详情页)保留独立折叠展开行为;
 * - 设置区里有文本/数字/密钥输入时,点「保存」用 fetch 提交(不刷新页面),并弹出提示。
 */
(function () {
  "use strict";

  var STORE_PREFIX = "gf-open:";
  var WB_PREFIX = "gf-wb:";
  var desktopMedia = window.matchMedia ? window.matchMedia("(min-width: 1024px)") : null;

  function isDesktopWorkbench() {
    return desktopMedia ? desktopMedia.matches : window.innerWidth >= 1024;
  }

  function loadStorage(key) {
    try {
      return localStorage.getItem(key);
    } catch (error) {
      return null;
    }
  }

  function saveStorage(key, value) {
    try {
      if (value === null) localStorage.removeItem(key);
      else localStorage.setItem(key, value);
    } catch (error) {
      /* 浏览器禁用存储时只是不记住,不影响使用 */
    }
  }

  function loadOpen(key, fallback) {
    var value = loadStorage(STORE_PREFIX + key);
    return value === null ? fallback : value === "1";
  }

  function saveOpen(key, open) {
    saveStorage(STORE_PREFIX + key, open ? "1" : "0");
  }

  function toast(message, tone) {
    if (window.appToast) window.appToast(message, tone);
  }

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : "";
  }

  // 先为所有 [data-gf-card] 绑定开关状态同步、条件字段联动与 AJAX 保存。
  document.querySelectorAll("[data-gf-card]").forEach(function (card) {
    var master = card.querySelector("[data-gf-master]");
    var state = card.querySelector("[data-gf-state]");
    var stateBadge = card.querySelector("[data-gf-state-badge]");

    function sync() {
      if (master) {
        var on = master.checked;
        card.classList.toggle("is-on", on);
        var labelText = on ? master.dataset.onText : master.dataset.offText;
        if (state) state.textContent = labelText;
        if (stateBadge && labelText) {
          stateBadge.textContent = labelText;
          stateBadge.className = "chip " + (on ? "chip-success" : "chip-muted");
        }
        // 触发回复右栏的未开启提示条随总开关实时显隐。
        card.querySelectorAll("[data-tr-off-tip]").forEach(function (tip) {
          tip.hidden = on;
        });
      }
      card.querySelectorAll("[data-gf-depends]").forEach(function (el) {
        var dependency = card.querySelector('input[type="checkbox"][name="' + el.dataset.gfDepends + '"]');
        el.classList.toggle("is-dim", !!dependency && !dependency.checked);
      });
      // 来源选择只控制字段可见性，不禁用或清空输入，确保隐藏的自定义 URL
      // 仍随 FormData 保存；切回 URL 模式及刷新页面后都能继续使用原地址。
      card.querySelectorAll("[data-gf-show-when]").forEach(function (el) {
        var dependency = card.elements.namedItem(el.dataset.gfShowWhen);
        el.hidden = !dependency || dependency.value !== el.dataset.gfShowValue;
      });
      // 运行模式:选中的那一项高亮
      card.querySelectorAll(".gf-mode").forEach(function (label) {
        var radio = label.querySelector('input[type="radio"]');
        if (radio) label.classList.toggle("is-selected", radio.checked);
      });
    }
    card.addEventListener("change", sync);
    card.addEventListener("autosave:failed", sync);
    sync();

    var saveUrl = card.dataset.gfSaveUrl;
    if (saveUrl) {
      card.addEventListener("submit", function (event) {
        event.preventDefault();
        // 带 form 属性的恢复/解绑按钮属于外部表单，保存时只锁定本卡片的提交按钮。
        var button = card.querySelector('.gf-foot button[type="submit"]:not([form])');
        if (button) button.disabled = true;
        fetch(saveUrl, {
          method: "POST",
          body: new FormData(card),
          credentials: "same-origin",
          headers: { "X-CSRF-Token": csrfToken(), "X-Requested-With": "fetch", Accept: "application/json" },
        })
          .then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (payload) { return { ok: response.ok && payload.ok === true, payload: payload }; });
          })
          .then(function (result) {
            if (!result.ok) {
              card.dispatchEvent(new CustomEvent("gf:save-failed", { bubbles: true, detail: result.payload }));
              toast(result.payload.notice || "保存失败，请稍后再试", "danger");
              return;
            }
            toast(result.payload.notice || "已保存", "success");
            // 本群插件卡片按保存回报同步指令摘要和继承状态，其他配置卡片不需要额外处理。
            card.dispatchEvent(new CustomEvent("gf:saved", { bubbles: true, detail: result.payload }));
            // 密钥只保存不回显:保存后清空输入框,并把提示改成"已配置"。
            card.querySelectorAll('input[type="password"]').forEach(function (input) {
              if (input.value) {
                input.value = "";
                input.placeholder = "已配置，留空则保持不变";
              }
            });
          })
          .catch(function () {
            var payload = { notice: "网络异常，保存失败" };
            card.dispatchEvent(new CustomEvent("gf:save-failed", { bubbles: true, detail: payload }));
            toast(payload.notice, "danger");
          })
          .then(function () { if (button) button.disabled = false; });
      });
    }

    // 独立卡片(不在主从工作台内，如插件详情页)保留原有各自展开/收起逻辑。
    if (card.closest("[data-gf-workbench]")) return;
    var toggle = card.querySelector("[data-gf-toggle]");
    var panel = card.querySelector("[data-gf-collapse]");
    if (!toggle || !panel) return;
    var key = card.dataset.gfKey || "";
    var open = loadOpen(key, card.dataset.gfOpen === "1");

    function apply() {
      panel.hidden = !open;
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      card.classList.toggle("is-open", open);
    }

    function flip() {
      open = !open;
      apply();
      saveOpen(key, open);
    }

    apply();
    toggle.addEventListener("click", flip);
    var title = card.querySelector("[data-gf-toggle-title]");
    if (title) title.addEventListener("click", flip);
  });

  // 主从工作台:左栏统一等高清单，右栏专注展示当前选中项(窄屏自动退化为单列互斥手风琴)。
  document.querySelectorAll("[data-gf-workbench]").forEach(function (workbench) {
    var wbName = workbench.dataset.gfWorkbench || "default";
    var storeKey = WB_PREFIX + window.location.pathname + ":" + wbName;
    var emptyPanel = workbench.querySelector("[data-gf-workbench-empty]");
    var items = [];
    workbench.querySelectorAll("[data-gf-card]").forEach(function (card) {
      var toggle = card.querySelector("[data-gf-toggle]");
      var panel = card.querySelector("[data-gf-collapse]");
      if (!toggle || !panel) return;
      items.push({ card: card, toggle: toggle, panel: panel, key: card.dataset.gfKey || "" });
    });
    if (!items.length) return;

    var activeItem = null;
    var resizeObserver = null;

    function visibleItems() {
      return items.filter(function (item) { return !item.card.hidden; });
    }

    function syncHeight() {
      if (!isDesktopWorkbench() || !activeItem || activeItem.card.hidden) {
        workbench.style.minHeight = "";
        return;
      }
      var panelHeight = activeItem.panel.offsetHeight;
      workbench.style.minHeight = panelHeight > 0 ? panelHeight + "px" : "";
    }

    function observeActive() {
      if (resizeObserver) {
        resizeObserver.disconnect();
        resizeObserver = null;
      }
      if (activeItem && typeof ResizeObserver === "function") {
        resizeObserver = new ResizeObserver(syncHeight);
        resizeObserver.observe(activeItem.panel);
      }
      syncHeight();
    }

    function setActive(target, persist) {
      activeItem = target || null;
      items.forEach(function (item) {
        var isCurrent = item === activeItem && !item.card.hidden;
        item.panel.hidden = !isCurrent;
        item.toggle.setAttribute("aria-expanded", isCurrent ? "true" : "false");
        item.card.classList.toggle("is-open", isCurrent);
      });
      if (emptyPanel) {
        emptyPanel.hidden = !isDesktopWorkbench() || !!activeItem || visibleItems().length === 0;
      }
      if (persist) {
        saveStorage(storeKey, activeItem ? activeItem.key : null);
      }
      observeActive();
    }

    function refreshSelection() {
      var visible = visibleItems();
      if (!visible.length) {
        setActive(null, false);
        return;
      }
      if (activeItem && !activeItem.card.hidden) {
        if (emptyPanel) emptyPanel.hidden = true;
        syncHeight();
        return;
      }
      if (isDesktopWorkbench()) {
        setActive(visible[0], false);
      } else {
        setActive(null, false);
      }
    }

    // 初始恢复上次选中的项；桌面端若无历史记录则默认选中第一项，保证右侧工作区饱满不留白。
    var savedKey = loadStorage(storeKey);
    var initial = null;
    if (savedKey) {
      initial = items.find(function (item) { return item.key === savedKey && !item.card.hidden; }) || null;
    }
    if (!initial && isDesktopWorkbench()) {
      initial = visibleItems()[0] || null;
    }
    setActive(initial, false);

    items.forEach(function (item) {
      function onActivate() {
        if (activeItem === item) {
          // 桌面主从分栏保持右栏常驻不关空；窄屏单列允许再次点击收起。
          if (!isDesktopWorkbench()) setActive(null, true);
          return;
        }
        setActive(item, true);
      }
      item.toggle.addEventListener("click", onActivate);
      var title = item.card.querySelector("[data-gf-toggle-title]");
      if (title) title.addEventListener("click", onActivate);
      // 面板内部 <details>(如收款明细、治理记录)展开收起后同步工作台高度。
      item.panel.addEventListener("toggle", syncHeight, true);
    });

    workbench.addEventListener("gf:workbench-refresh", refreshSelection);
    if (desktopMedia && typeof desktopMedia.addEventListener === "function") {
      desktopMedia.addEventListener("change", refreshSelection);
    }
    window.addEventListener("resize", syncHeight);
  });
})();

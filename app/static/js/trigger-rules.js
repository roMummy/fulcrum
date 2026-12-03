/* 触发规则交互：支持独立编辑页与群功能主从工作台右栏内嵌管理。
 * 选触发类型/回复类型后只显示对应字段并禁用隐藏项；在工作台右栏内完成列表、新建、编辑、删除与启停，不跳离群功能页。 */
(function () {
  "use strict";

  var MAX_ACTIONS = 6;

  function csrfToken() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.content : "";
  }

  function toast(message, tone) {
    if (window.appToast) window.appToast(message, tone || "success");
  }

  function setGroup(group, visible) {
    group.hidden = !visible;
    group.querySelectorAll("input, select, textarea").forEach(function (el) { el.disabled = !visible; });
  }

  function checkedValue(container) {
    var input = container && container.querySelector("input:checked");
    return input ? input.value : "";
  }

  function syncTrigger(form) {
    var value = checkedValue(form.querySelector("[data-tr-trigger-select]"));
    form.querySelectorAll("[data-tr-trigger]").forEach(function (group) { setGroup(group, group.dataset.trTrigger === value); });
    form.querySelectorAll("[data-tr-vars]").forEach(function (note) { note.hidden = note.dataset.trVars !== value; });
  }

  function syncAction(block) {
    var value = checkedValue(block.querySelector("[data-tr-action-type]"));
    block.querySelectorAll("[data-tr-action-fields]").forEach(function (group) { setGroup(group, group.dataset.trActionFields === value); });
  }

  function blocks(form) { return form.querySelectorAll("[data-tr-action-block]"); }

  function refreshButtons(form) {
    var count = blocks(form).length;
    form.querySelectorAll("[data-tr-remove-action]").forEach(function (button) { button.hidden = count <= 1; });
    var add = form.querySelector("[data-tr-add-action]");
    if (add) add.hidden = count >= MAX_ACTIONS;
  }

  function nextIndex(form) {
    var max = -1;
    form.querySelectorAll('input[name="action_idx"]').forEach(function (input) { max = Math.max(max, parseInt(input.value, 10) || 0); });
    return max + 1;
  }

  function initForm(form) {
    if (!form) return;
    syncTrigger(form);
    blocks(form).forEach(syncAction);
    refreshButtons(form);
  }

  function notifyWorkbenchHeight() {
    window.dispatchEvent(new Event("resize"));
  }

  function syncPanelOffTip(panel) {
    var card = panel.closest("[data-gf-card]");
    var master = card && card.querySelector("[data-gf-master]");
    if (!master) return;
    panel.querySelectorAll("[data-tr-off-tip]").forEach(function (tip) {
      tip.hidden = master.checked;
    });
  }

  function renderPanelList(panel, html, count) {
    panel.innerHTML = html;
    panel._lastListHtml = html;
    syncPanelOffTip(panel);
    if (typeof count === "number") {
      var card = panel.closest("[data-gf-card]");
      var meta = card && card.querySelector("[data-gf-meta]");
      if (meta) meta.textContent = count + " 条";
    }
    notifyWorkbenchHeight();
  }

  function loadPanelForm(panel, url) {
    if (!panel._lastListHtml && !panel.querySelector("[data-tr-inline-form]")) {
      panel._lastListHtml = panel.innerHTML;
    }
    panel.classList.add("is-loading");
    fetch(url, {
      credentials: "same-origin",
      headers: { "X-Requested-With": "fetch", Accept: "text/html" },
    })
      .then(function (response) {
        if (!response.ok) throw new Error("load failed");
        return response.text();
      })
      .then(function (html) {
        panel.innerHTML = html;
        panel.querySelectorAll("[data-tr-form]").forEach(initForm);
        notifyWorkbenchHeight();
      })
      .catch(function () {
        toast("加载规则表单失败，请稍后再试", "danger");
      })
      .then(function () {
        panel.classList.remove("is-loading");
      });
  }

  function restorePanelList(panel) {
    if (panel._lastListHtml) {
      renderPanelList(panel, panel._lastListHtml);
      return;
    }
    var listUrl = panel.dataset.trListUrl;
    if (!listUrl) return;
    panel.classList.add("is-loading");
    fetch(listUrl, {
      credentials: "same-origin",
      headers: { "X-Requested-With": "fetch", Accept: "text/html" },
    })
      .then(function (response) {
        if (!response.ok) throw new Error("load failed");
        return response.text();
      })
      .then(function (html) {
        renderPanelList(panel, html);
      })
      .catch(function () {
        toast("刷新规则列表失败，请稍后再试", "danger");
      })
      .then(function () {
        panel.classList.remove("is-loading");
      });
  }

  document.addEventListener("change", function (event) {
    // 列表内规则开关同步置灰态
    if (event.target.matches && event.target.matches("[data-tr-rule-switch]")) {
      var item = event.target.closest("[data-tr-rule-item]");
      if (item) item.classList.toggle("is-off", !event.target.checked);
    }
    var form = event.target.closest && event.target.closest("[data-tr-form]");
    if (!form) return;
    if (event.target.closest("[data-tr-trigger-select]")) {
      syncTrigger(form);
      notifyWorkbenchHeight();
    }
    if (event.target.closest("[data-tr-action-type]")) {
      syncAction(event.target.closest("[data-tr-action-block]"));
      notifyWorkbenchHeight();
    }
    // 文件选择器:选好文件后把文件名显示出来
    if (event.target.type === "file") {
      var label = event.target.closest(".ui-file");
      var nameEl = label && label.querySelector("[data-ui-file-name]");
      if (nameEl) {
        var file = event.target.files && event.target.files[0];
        nameEl.textContent = file ? file.name : nameEl.dataset.empty;
        label.classList.toggle("has-file", !!file);
        var remove = event.target.closest("[data-tr-file]").querySelector("[data-tr-remove]");
        if (file && remove) remove.value = "";
      }
    }
  });

  document.addEventListener("autosave:failed", function (event) {
    if (event.target.matches && event.target.matches("[data-tr-rule-switch]")) {
      var item = event.target.closest("[data-tr-rule-item]");
      if (item) item.classList.toggle("is-off", !event.target.checked);
    }
  });

  // 变量标签:点一下插入到最近聚焦过的、允许用变量的输入框里的光标处
  var lastTarget = null;
  document.addEventListener("focusin", function (event) {
    if (event.target.matches && event.target.matches("[data-tr-var-target]")) lastTarget = event.target;
  });

  function insertVariable(button) {
    var target = lastTarget;
    if (!target || target.disabled || !document.contains(target)) {
      toast("请先点一下要填写的输入框,再点变量", "danger");
      return;
    }
    var token = button.dataset.trInsert;
    var start = target.selectionStart == null ? target.value.length : target.selectionStart;
    var end = target.selectionEnd == null ? start : target.selectionEnd;
    target.value = target.value.slice(0, start) + token + target.value.slice(end);
    target.focus();
    target.setSelectionRange(start + token.length, start + token.length);
  }

  document.addEventListener("mousedown", function (event) {
    // 点变量标签时不要让输入框失去焦点,否则光标位置会丢
    if (event.target.closest && event.target.closest("[data-tr-insert]")) event.preventDefault();
  });

  document.addEventListener("click", function (event) {
    var insert = event.target.closest && event.target.closest("[data-tr-insert]");
    if (insert) {
      insertVariable(insert);
      return;
    }

    var openBtn = event.target.closest && event.target.closest("[data-tr-open-form]");
    if (openBtn) {
      var panel = openBtn.closest("[data-tr-panel]");
      if (panel) {
        loadPanelForm(panel, openBtn.dataset.trOpenForm);
        return;
      }
    }

    var cancelBtn = event.target.closest && event.target.closest("[data-tr-cancel]");
    if (cancelBtn) {
      var cancelPanel = cancelBtn.closest("[data-tr-panel]");
      if (cancelPanel) {
        restorePanelList(cancelPanel);
        return;
      }
    }

    var deleteBtn = event.target.closest && event.target.closest("[data-tr-delete-url]");
    if (deleteBtn) {
      var deletePanel = deleteBtn.closest("[data-tr-panel]");
      if (!deletePanel) return;
      var ruleName = deleteBtn.dataset.trDeleteName || "";
      var url = deleteBtn.dataset.trDeleteUrl;
      var confirmPromise = window.appDialog
        ? window.appDialog.confirm({
            title: "删除规则「" + ruleName + "」?",
            message: "规则和它上传的图片、语音、视频素材都会一并删除,无法恢复。",
            tone: "danger",
            confirmText: "删除",
          })
        : Promise.resolve(true);
      confirmPromise.then(function (ok) {
        if (!ok) return;
        deleteBtn.disabled = true;
        var formData = new FormData();
        formData.append("csrf_token", csrfToken());
        fetch(url, {
          method: "POST",
          body: formData,
          credentials: "same-origin",
          headers: { "X-Requested-With": "fetch", "X-CSRF-Token": csrfToken(), Accept: "application/json" },
        })
          .then(function (response) {
            return response.json().catch(function () { return {}; }).then(function (payload) {
              return { ok: response.ok && payload.ok === true, payload: payload };
            });
          })
          .then(function (result) {
            if (!result.ok) {
              toast(result.payload.notice || "删除失败，请稍后再试", "danger");
              deleteBtn.disabled = false;
              return;
            }
            toast(result.payload.notice || "规则已删除", "success");
            renderPanelList(deletePanel, result.payload.html, result.payload.count);
          })
          .catch(function () {
            toast("网络异常，删除失败", "danger");
            deleteBtn.disabled = false;
          });
      });
      return;
    }

    var form = event.target.closest && event.target.closest("[data-tr-form]");
    if (!form) return;
    if (event.target.matches("[data-tr-add-action]")) {
      if (blocks(form).length >= MAX_ACTIONS) return;
      var panelWrap = form.closest("[data-tr-panel]");
      var template = (panelWrap && panelWrap.querySelector("[data-tr-action-template]")) || document.getElementById("tr-action-template");
      if (!template) return;
      var holder = document.createElement("div");
      holder.innerHTML = template.innerHTML.split("__IDX__").join(String(nextIndex(form)));
      var block = holder.firstElementChild;
      form.querySelector("[data-tr-actions]").appendChild(block);
      syncAction(block);
      refreshButtons(form);
      notifyWorkbenchHeight();
    }
    var clear = event.target.closest("[data-tr-file-clear]");
    if (clear) {
      // 去掉已上传的文件:标记删除,保存时才真正生效;再点一次撤销
      var wrap = clear.closest("[data-tr-file]");
      var remove = wrap.querySelector("[data-tr-remove]");
      var nameEl = wrap.querySelector("[data-ui-file-name]");
      var removing = remove.value !== "1";
      remove.value = removing ? "1" : "";
      wrap.classList.toggle("is-removed", removing);
      clear.textContent = removing ? "撤销去掉" : "去掉这个文件";
      nameEl.textContent = removing ? "保存后将去掉这个文件" : "已上传,重新选择可替换";
    }
    if (event.target.matches("[data-tr-remove-action]")) {
      if (blocks(form).length <= 1) return;
      event.target.closest("[data-tr-action-block]").remove();
      refreshButtons(form);
      notifyWorkbenchHeight();
    }
  });

  // 右栏内嵌规则表单异步提交（含 multipart 素材上传与 422 原地校验回显）
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement) || !form.matches("[data-tr-inline-form]")) return;
    var panel = form.closest("[data-tr-panel]");
    if (!panel) return;
    event.preventDefault();
    var submitBtn = form.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    fetch(form.action, {
      method: "POST",
      body: new FormData(form),
      credentials: "same-origin",
      headers: { "X-Requested-With": "fetch", "X-CSRF-Token": csrfToken(), Accept: "application/json, text/html" },
    })
      .then(function (response) {
        if (response.status === 422) {
          return response.text().then(function (html) { return { status: 422, html: html }; });
        }
        return response.json().catch(function () { return {}; }).then(function (payload) {
          return { status: response.status, ok: response.ok && payload.ok === true, payload: payload };
        });
      })
      .then(function (result) {
        if (result.status === 422) {
          panel.innerHTML = result.html;
          panel.querySelectorAll("[data-tr-form]").forEach(initForm);
          notifyWorkbenchHeight();
          return;
        }
        if (!result.ok) {
          toast((result.payload && result.payload.notice) || "保存失败，请稍后再试", "danger");
          if (submitBtn) submitBtn.disabled = false;
          return;
        }
        toast(result.payload.notice || "规则已保存", "success");
        renderPanelList(panel, result.payload.html, result.payload.count);
      })
      .catch(function () {
        toast("网络异常，保存失败", "danger");
        if (submitBtn) submitBtn.disabled = false;
      });
  });

  document.querySelectorAll("[data-tr-form]").forEach(initForm);
})();

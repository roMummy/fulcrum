(() => {
  const root = '/tenant/ai-providers';
  const one = (selector, node = document) => node.querySelector(selector);
  const all = (selector, node = document) => Array.from(node.querySelectorAll(selector));
  const workbench = one('[data-provider-workbench]');
  const active = workbench?.dataset.activeProvider;
  const params = new URLSearchParams(location.search);
  const channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel('fulcrum-ai-providers') : null;
  const post = async (action, data, signal) => {
    try {
      const response = await fetch(action, {method: 'POST', body: data, headers: {Accept: 'application/json'}, signal});
      if (response.headers.get('content-type')?.includes('application/json')) {
        const result = await response.json();
        return {...result, ok: response.ok && result.ok, message: result.message || '当前会话无法完成此操作，请刷新后重试。'};
      }
    } catch (error) {
      if (signal?.aborted) throw error;
    }
    return {ok: false, message: '未能确认操作结果，请检查网络或刷新后重试。'};
  };
  const announceChange = () => channel?.postMessage('changed');
  window.aiProviderWrite = {post, announceChange};

  const addDialog = one('#provider-add');
  if (addDialog) {
    const form = one('[data-add-form]', addDialog);
    const list = one('[data-add-templates]', addDialog);
    const search = one('[data-add-search]', addDialog);
    const error = one('[data-add-error]', addDialog);
    const custom = one('[data-add-custom]', form);
    const region = one('[data-add-region]', form);
    const templates = all('[data-add-template]', addDialog);
    let source;
    let initiator;
    let pending = false;
    const choose = (button) => {
      if (pending) return;
      source = button;
      error.textContent = '';
      const regions = Object.keys(JSON.parse(button.dataset.regions));
      const blank = button.dataset.blank === 'true';
      form.reset();
      form.elements.template.value = button.dataset.addTemplate;
      form.elements.protocol.value = button.dataset.protocol;
      all('input, select', custom).forEach((field) => { field.disabled = !blank; });
      form.elements.name.required = form.elements.api_base.required = blank;
      form.elements.region.replaceChildren(...regions.map((name) => new Option(name, name)));
      form.elements.region.disabled = !regions.length;
      custom.hidden = !blank;
      region.hidden = !regions.length;
      if (!blank && !regions.length) {
        submit();
        return;
      }
      list.hidden = true;
      form.hidden = false;
      (blank ? form.elements.name : form.elements.region).focus();
    };
    async function submit() {
      if (pending) return;
      pending = true;
      addDialog.setAttribute('aria-busy', 'true');
      const result = await post(form.action, new FormData(form));
      pending = false;
      addDialog.removeAttribute('aria-busy');
      if (result.ok) {
        announceChange();
        location.assign(`${root}?provider_id=${result.provider_id}&focus=key`);
      } else {
        error.textContent = result.message;
      }
    }
    const show = (trigger) => {
      initiator = trigger;
      list.hidden = false;
      form.hidden = true;
      error.textContent = '';
      search.value = '';
      search.dispatchEvent(new Event('input'));
      addDialog.showModal();
      search.focus();
    };
    all('[data-add-trigger]').forEach((trigger) => trigger.addEventListener('click', (event) => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      show(trigger);
    }));
    one('[data-modal-close]', addDialog).addEventListener('click', () => { if (!pending) addDialog.close(); });
    addDialog.addEventListener('cancel', (event) => { if (pending) event.preventDefault(); });
    addDialog.addEventListener('close', () => initiator?.focus());
    form.addEventListener('submit', (event) => { event.preventDefault(); submit(); });
    one('[data-add-back]', addDialog).addEventListener('click', () => {
      form.hidden = true;
      list.hidden = false;
      source?.focus();
    });
    templates.forEach((button) => button.addEventListener('click', () => choose(button)));
    search.addEventListener('input', () => {
      const query = search.value.trim().toLowerCase();
      templates.forEach((node) => { node.hidden = !node.dataset.search.toLowerCase().includes(query); });
      all('[data-add-group]', list).forEach((group) => { group.hidden = !one('[data-add-template]:not([hidden])', group); });
      one('[data-add-no-results]', addDialog).hidden = templates.some((button) => !button.hidden);
    });
    search.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && !event.isComposing) templates.find((button) => !button.disabled && !button.hidden)?.click();
    });
    if (params.get('focus') === 'add') show(all('[data-add-trigger]').find((trigger) => trigger.offsetParent));
  }

  const rail = all('[data-rail-provider]');
  const railLinks = all('.ai-provider-rail .ai-provider-link');
  one('[data-mobile-provider]')?.addEventListener('change', (event) => event.target.form.requestSubmit());
  const csrf = one('input[name="csrf_token"]')?.value;
  let deleting = false;
  async function remove(id, trigger) {
    if (deleting) return;
    const row = rail.find((element) => element.dataset.railProvider === id);
    if (!row) return;
    deleting = true;
    const points = [`移除 ${row.dataset.modelCount} 个启用的模型`, '删除连接和保存的密钥'];
    if (row.dataset.references) points.push(`以下配置将解除绑定：${row.dataset.references}`);
    const confirmed = await window.appDialog.confirm({title: `删除「${row.dataset.name}」？`, points, tone: 'danger', confirmText: '删除'});
    if (!confirmed) {
      deleting = false;
      trigger.focus();
      return;
    }
    const data = new FormData();
    data.set('csrf_token', csrf);
    data.set('unbind', 'on');
    data.set('revision', row.dataset.revision);
    const result = await post(`${root}/${id}/delete`, data);
    deleting = false;
    if (result.ok) {
      announceChange();
      const index = rail.indexOf(row);
      const next = id === active ? rail[index + 1] || rail[index - 1] : rail.find((item) => item.dataset.railProvider === active);
      location.assign(next ? `${root}?provider_id=${next.dataset.railProvider}&focus=rail` : `${root}?${rail.length > 1 ? 'view=all' : 'focus=add-link'}`);
    } else {
      await window.appDialog.alert({title: '删除供应商失败', message: result.message, tone: 'danger'});
      trigger.focus();
    }
  }
  function openRailMenu(row, trigger) {
    if (!one('[data-delete-provider]', row)) return;
    one('[data-provider-context-menu]')?.remove();
    const menu = document.createElement('button');
    menu.type = 'button';
    menu.className = 'btn btn-secondary ai-provider-context-menu';
    menu.dataset.providerContextMenu = '';
    menu.textContent = '删除服务商…';
    row.append(menu);
    menu.focus();
    menu.addEventListener('blur', () => menu.remove());
    menu.addEventListener('keydown', (event) => { if (event.key === 'Escape') trigger.focus(); });
    menu.addEventListener('click', () => { menu.remove(); remove(row.dataset.railProvider, trigger); });
  }
  railLinks.forEach((link, index) => {
    const row = link.closest('[data-rail-provider]');
    link.addEventListener('keydown', (event) => {
      const next = {ArrowDown: index + 1, ArrowUp: index - 1, Home: 0, End: railLinks.length - 1}[event.key];
      if (next !== undefined) {
        event.preventDefault();
        railLinks[next]?.focus();
      }
      if (!row || !one('[data-delete-provider]', row)) return;
      if (event.key === 'Delete') { event.preventDefault(); remove(row.dataset.railProvider, link); }
      if (event.key === 'ContextMenu' || (event.key === 'F10' && event.shiftKey)) {
        event.preventDefault();
        openRailMenu(row, link);
      }
    });
    row?.addEventListener('contextmenu', (event) => {
      if (!one('[data-delete-provider]', row)) return;
      event.preventDefault();
      openRailMenu(row, link);
    });
  });
  all('[data-delete-provider]').forEach((button) => button.addEventListener('click', () => remove(button.dataset.deleteProvider, button)));
  if (params.get('focus') === 'rail') (one('.ai-provider-link[aria-current]')?.offsetParent ? one('.ai-provider-link[aria-current]') : one('[data-mobile-provider]'))?.focus();
  if (params.get('focus') === 'add-link') all('[data-add-trigger]').find((link) => link.offsetParent)?.focus();

  const connection = one('[data-inline-connection]');
  const refresh = one('[data-provider-refresh]');
  let pendingRefresh = false;
  async function refreshCatalog() {
    if (!refresh || pendingRefresh) return;
    pendingRefresh = true;
    const status = one('[data-catalog-source]');
    status.dataset.state = 'pending';
    status.textContent = '正在拉取模型列表…';
    const result = await post(refresh.action, new FormData(refresh));
    pendingRefresh = false;
    if (result.updated) {
      announceChange();
      // 用户可能已在编辑密钥或地址，保留当前输入并等待失焦后的同步。
      if (!editing()) location.replace(`${root}?provider_id=${active}`);
      else status.textContent = result.message;
    } else if (!result.pending) {
      status.dataset.state = 'error';
      status.textContent = result.message;
    }
  }
  refresh?.addEventListener('submit', (event) => { event.preventDefault(); refreshCatalog(); });

  let writes = Promise.resolve(true);
  let writing = 0;
  let dirty = false;
  let markStale = () => {};
  const editing = () => writing > 0 || dirty || deleting || Boolean(one('dialog[open]') || one('[data-provider-rename]:not([hidden])') || one('[data-provider-catalog] [aria-busy=true]'));

  if (connection) {
    const fields = connection.elements;
    const error = one('#provider-inline-error');
    const feedback = one('[data-inline-feedback]');
    const protocolButton = one('[data-protocol-trigger]');
    const statusKey = one('[data-inline-key-status]');
    const nameButton = one('[data-provider-name]');
    const name = one('[data-provider-rename]');
    const nameError = one('[data-provider-name-error]');
    const restore = one('[data-restore-address]');
    const region = one('[data-provider-region]');
    const headRows = one('[data-header-rows]');
    const savedHeaderNames = one('[data-header-status]');
    let headerNames = [];
    let proxyAddress = fields.proxy_url.value;
    const revisions = () => all('input[name="revision"]', workbench);
    const syncRevision = (value) => {
      revisions().forEach((field) => { field.value = value; if (field.dataset.currentRevision !== undefined) field.dataset.currentRevision = value; });
      const row = rail.find((item) => item.dataset.railProvider === active);
      if (row) row.dataset.revision = value;
    };
    function updateConnection(state, adopted = false) {
      const old = connection.dataset.version;
      connection.dataset.version = state.version;
      connection.dataset.ready = String(state.ready);
      syncRevision(state.revision);
      if (old !== state.version && !adopted) markStale(state.version);
      if (adopted) fields.protocol.value = state.protocol;
      statusKey.textContent = state.key_configured ? '已设置' : state.key_env ? `env:${state.key_env}${state.env_available ? '' : ' · 环境里没有这个变量'}` : '未设置';
      one('[data-inline-clear="clear_key"]').hidden = !state.key_configured && !state.key_env;
      one('[data-inline-clear="clear_headers"]').hidden = !state.headers_configured;
      protocolButton.disabled = !state.ready;
      all('[data-check-needs-ready]').forEach((button) => { button.disabled = !state.ready; });
      const liveStatus = one('[data-provider-enabled-status]');
      liveStatus.textContent = state.enabled ? '已启用' : '已停用';
      liveStatus.classList.toggle('chip-success', state.enabled);
      liveStatus.classList.toggle('chip-muted', !state.enabled);
      one('[data-protocol-help]').hidden = state.ready;
      if (refresh) one('button', refresh).disabled = !state.ready;
      const refreshHelp = one('[data-refresh-help]');
      if (refreshHelp) refreshHelp.hidden = state.ready;
      if (restore) {
        if (region) region.value = Array.from(region.options).some((option) => option.value === fields.api_base.value) ? fields.api_base.value : '';
        restore.hidden = fields.api_base.value === restore.dataset.restoreAddress || Boolean(region?.value);
      }
      if (old !== state.version && one('[data-catalog-source]')) {
        one('[data-catalog-source]').textContent = '连接配置已改，请重新拉取';
      }
      if (JSON.stringify(headerNames) !== JSON.stringify(state.header_names)) renderHeaders(state.header_names);
    }

    function save(extra = {}, {nameOnly = false, auto = false} = {}) {
      const data = new FormData(connection);
      if (nameOnly) {
        for (const key of ['protocol', 'api_key', 'headers']) data.delete(key);
        data.set('inline', 'name');
      } else if (!fields.api_base.reportValidity()) {
        error.textContent = '请填写有效的 HTTP(S) 接口地址。';
        return Promise.resolve(false);
      }
      for (const [key, value] of Object.entries(extra)) data.set(key, value);
      writing += 1;
      writes = writes.then(async () => {
        data.set('revision', fields.revision.value);
        if (!nameOnly) data.set('name', fields.name.value);
        feedback.textContent = '正在保存…';
        const result = await post(connection.action, data);
        writing -= 1;
        feedback.textContent = result.ok ? '已保存' : '';
        (nameOnly ? nameError : error).textContent = result.ok ? '' : result.message;
        if (!result.ok) return false;
        if (!nameOnly && data.get('api_key') === fields.api_key.value) fields.api_key.value = '';
        if (nameOnly) {
          fields.name.value = result.name;
          name.value = result.name;
          nameButton.firstChild.textContent = result.name + ' ';
          const current = one('.ai-provider-link[aria-current] strong');
          if (current) current.textContent = result.name;
          const ownRow = rail.find((item) => item.dataset.railProvider === active);
          if (ownRow) ownRow.dataset.name = result.name;
        }
        if (!nameOnly) dirty = false;
        proxyAddress = fields.proxy_url.value;
        updateConnection(result.connection);
        announceChange();
        if (auto && result.connection.ready && refresh && refresh.dataset.auto !== 'done') {
          refresh.dataset.auto = 'done';
          refreshCatalog();
        }
        return true;
      });
      return writes;
    }

    const commitField = (field) => {
      if (field === fields.api_key && !field.value.trim()) return;
      if (field === fields.proxy_url && fields.proxy_mode.value === 'custom' && !field.value.trim()) {
        field.value = proxyAddress;
        if (!field.value) error.textContent = '请填写自定义代理地址。';
        return;
      }
      save({}, {auto: field === fields.api_key && refresh?.dataset.auto === 'waiting'});
    };
    for (const field of [fields.api_base, fields.api_key, fields.proxy_url]) {
      field.addEventListener('input', () => { dirty = true; });
      field.addEventListener('change', () => commitField(field));
      field.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); field.blur(); }
      });
    }
    for (const field of [fields.enabled, fields.protocol, fields.auth_mode, fields.proxy_mode]) {
      field.addEventListener('change', () => {
        one('[data-inline-key]').hidden = fields.auth_mode.value === 'none';
        one('[data-inline-proxy]').hidden = fields.proxy_mode.value !== 'custom';
        if (field === fields.proxy_mode && field.value === 'custom' && !fields.proxy_url.value) {
          fields.proxy_url.focus();
          return;
        }
        save({}, {auto: field === fields.auth_mode && refresh?.dataset.auto === 'waiting'});
      });
    }
    connection.addEventListener('submit', (event) => event.preventDefault());
    [region, restore].filter(Boolean).forEach((control) => control.addEventListener(control === region ? 'change' : 'click', () => {
      const address = control === region ? region.value : restore.dataset.restoreAddress;
      if (address) { fields.api_base.value = address; save(); }
      else fields.api_base.focus();
    }));
    all('[data-inline-clear]').forEach((button) => button.addEventListener('click', async () => {
      if (!await window.appDialog.confirm({title: button.textContent.trim() + '？', confirmText: '清除', tone: 'danger'})) return;
      if (button.dataset.inlineClear === 'clear_key') fields.api_key.value = '';
      await save({[button.dataset.inlineClear]: 'on'});
    }));

    nameButton.addEventListener('click', () => {
      nameButton.hidden = false;
      nameButton.closest('h2').hidden = true;
      name.hidden = false;
      name.focus();
      name.select();
    });
    const finishName = () => {
      name.value = fields.name.value;
      name.hidden = true;
      nameButton.closest('h2').hidden = false;
      nameError.textContent = '';
    };
    let renaming = false;
    async function commitName() {
      if (renaming || name.hidden) return;
      const value = name.value.trim();
      if (!value || value === fields.name.value) { finishName(); return; }
      renaming = true;
      if (await save({name: value}, {nameOnly: true})) finishName();
      renaming = false;
    }
    name.addEventListener('blur', commitName);
    name.addEventListener('keydown', async (event) => {
      if (event.key === 'Escape') { finishName(); nameButton.focus(); }
      if (event.key === 'Enter' && !event.isComposing) {
        event.preventDefault();
        await commitName();
        (name.hidden ? nameButton : name).focus();
      }
    });

    function headerRow(saved = '') {
      const row = document.createElement('div');
      row.className = 'ai-provider-header-row';
      const key = document.createElement('input');
      key.setAttribute('aria-label', '请求头名称');
      key.value = saved;
      key.placeholder = 'X-Header';
      key.readOnly = Boolean(saved);
      const value = document.createElement('input');
      value.type = 'password';
      value.autocomplete = 'new-password';
      value.setAttribute('aria-label', '请求头值');
      value.placeholder = saved ? '已保存，输入可替换' : '值或 env:变量名';
      const removeHeader = document.createElement('button');
      removeHeader.className = 'btn btn-ghost btn-small';
      removeHeader.type = 'button';
      removeHeader.textContent = '移除';
      const headerError = document.createElement('small');
      headerError.className = 'section-meta';
      async function writeHeader() {
        const fieldName = key.value.trim().toLowerCase();
        const raw = value.value.trim();
        if (!fieldName || !raw) {
          headerError.textContent = saved && !raw ? '' : '填写请求头名称和值后保存';
          return;
        }
        if (!saved && headerNames.includes(fieldName)) { headerError.textContent = '请求头名称已存在'; return; }
        headerError.textContent = '';
        const result = await save({header_delta: JSON.stringify([[fieldName, raw]])});
        if (result) {
          value.value = '';
          headerError.textContent = /key|token|authorization|secret/i.test(fieldName) && !raw.startsWith('env:') ? '凭据值可使用环境变量' : '';
        }
      }
      [key, value].forEach((field) => field.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); field.blur(); }
      }));
      row.addEventListener('focusout', (event) => { if (!row.contains(event.relatedTarget) && value.value) writeHeader(); });
      removeHeader.addEventListener('click', async () => {
        if (!saved || await save({header_delta: JSON.stringify([[saved, null]])})) row.remove();
      });
      row.append(key, value, removeHeader, headerError);
      headRows.append(row);
      return key;
    }
    function renderHeaders(names) {
      headerNames = names;
      headRows.replaceChildren();
      names.forEach(headerRow);
      savedHeaderNames.textContent = '';
    }
    renderHeaders(savedHeaderNames.textContent.split('、').filter(Boolean));
    one('[data-header-add]').addEventListener('click', () => headerRow().focus());

    const protocolTemplate = one('[data-protocol-template]');
    if (protocolTemplate) {
      const host = one('[data-inline-protocol-results]');
      host.append(protocolTemplate.content.cloneNode(true));
      const panel = one('[data-protocol-check]', host);
      const model = one('input[name="model"]', panel);
      const trigger = one('[data-protocol-run]', panel);
      const status = one('[data-protocol-status]', panel);
      const rows = all('[data-protocol-result]', panel);
      let pending;
      let version;
      panel.hidden = true;
      markStale = (next) => {
        if (version === undefined || version === next) return;
        panel.dataset.stale = 'true';
        status.textContent = '配置已改，请重新检测';
        all('[data-adopt-protocol]', panel).forEach((button) => { button.disabled = true; });
      };
      function showCurrent() {
        rows.forEach((row) => {
          const current = row.dataset.protocolResult === fields.protocol.value;
          one('[data-protocol-current]', row).hidden = !current;
          one('[data-adopt-protocol]', row).hidden = current || row.dataset.passed !== 'true';
        });
      }
      async function detect() {
        if (pending) { pending.abort(); return; }
        if (!await writes || !fields.api_base.reportValidity() || connection.dataset.ready !== 'true') return;
        panel.hidden = false;
        if (!model.value.trim()) { status.textContent = '请输入一个模型 ID 后检测。'; model.focus(); return; }
        pending = new AbortController();
        const signal = pending.signal;
        version = connection.dataset.version;
        panel.dataset.stale = 'false';
        protocolButton.textContent = '取消协议检测';
        protocolButton.focus();
        trigger.disabled = true;
        status.textContent = `正在用 ${model.value.trim()} 检测四种协议，每种发送一次真实请求…`;
        const answers = await Promise.all(rows.map(async (row) => {
          const output = one('[data-protocol-message]', row);
          const detail = one('[data-protocol-detail]', row);
          const adopt = one('[data-adopt-protocol]', row);
          const copy = one('[data-copy-snippet]', row);
          row.hidden = false;
          row.dataset.passed = '';
          adopt.disabled = false;
          adopt.hidden = copy.hidden = true;
          output.dataset.state = 'pending';
          output.textContent = '检测中…';
          detail.textContent = detail.title = '';
          const data = new FormData();
          Object.entries({csrf_token: csrf, model: model.value.trim(), kind: 'protocol', protocol: row.dataset.protocolResult, version}).forEach(([key, value]) => data.set(key, value));
          try {
            const result = await post(panel.dataset.action, data, signal);
            row.dataset.passed = String(result.ok);
            output.dataset.state = result.ok ? 'success' : 'error';
            output.textContent = result.message;
            detail.textContent = [result.path, result.snippet?.slice(0, 180)].filter(Boolean).join(' · ');
            detail.title = result.snippet || '';
            copy.hidden = !result.snippet;
            copy.textContent = '复制服务商原文';
            return result.ok;
          } catch {
            output.textContent = '结果未知';
            return false;
          }
        }));
        pending = null;
        trigger.disabled = false;
        protocolButton.textContent = '检测协议';
        status.textContent = signal.aborted ? '已取消协议检测' : `${answers.filter(Boolean).length} 种协议可用 · ${model.value.trim()}`;
        showCurrent();
        if (!signal.aborted) markStale(connection.dataset.version);
      }
      protocolButton.addEventListener('click', detect);
      trigger.addEventListener('click', detect);
      model.addEventListener('keydown', (event) => { if (event.key === 'Enter' && !event.isComposing) { event.preventDefault(); detect(); } });
      window.addEventListener('pagehide', () => pending?.abort());
      rows.forEach((row) => {
        const adopt = one('[data-adopt-protocol]', row);
        adopt.addEventListener('click', async () => {
          adopt.disabled = true;
          const data = new FormData();
          Object.entries({csrf_token: csrf, protocol: row.dataset.protocolResult, version}).forEach(([key, value]) => data.set(key, value));
          writing += 1;
          const result = await post(`${root}/${active}/adopt-protocol`, data);
          writing -= 1;
          if (result.ok) {
            version = result.connection.version;
            updateConnection(result.connection, true);
            showCurrent();
            announceChange();
          } else {
            status.textContent = result.message;
            if (result.stale) panel.dataset.stale = 'true';
            else adopt.disabled = false;
          }
        });
        const copy = one('[data-copy-snippet]', row);
        copy.addEventListener('click', async () => {
          try {
            const snippet = one('[data-protocol-detail]', row).title;
            if (navigator.clipboard?.writeText) await navigator.clipboard.writeText(snippet);
            else {
              const field = document.createElement('textarea');
              field.className = 'sr-only';
              field.value = snippet;
              document.body.append(field);
              field.select();
              const copied = document.execCommand('copy');
              field.remove();
              copy.focus();
              if (!copied) throw new Error();
            }
            copy.textContent = '已复制';
          } catch { copy.textContent = '复制失败'; }
        });
      });
    }
    if (params.get('focus') === 'key' && fields.auth_mode.value !== 'none') fields.api_key.focus();
    if (params.get('focus') === 'name') nameButton.focus();
    if (refresh?.dataset.auto === 'true') { refresh.dataset.auto = 'done'; refreshCatalog(); }
  }

  const iconForm = one('[data-icon-form]');
  if (iconForm) {
    const error = one('[data-icon-error]');
    const fileInput = one('[data-icon-file]');
    const buttons = all('button, input', iconForm);
    const dialog = iconForm.closest('dialog');
    let busy = false;
    dialog.addEventListener('cancel', (event) => { if (busy) event.preventDefault(); });
    async function setIcon(icon, picture) {
      if (busy) return;
      busy = true;
      buttons.forEach((field) => { field.disabled = true; });
      error.textContent = '';
      try {
        const data = new FormData();
        data.set('csrf_token', csrf);
        data.set('revision', iconForm.elements.revision.value);
        data.set('icon', icon);
        if (picture) {
          if (!picture.type.startsWith('image/') || /svg/i.test(picture.type + picture.name.slice(-4))) throw new Error('请选择图片，图标不接受 SVG。');
          if (picture.size > 8 * 1024 * 1024) throw new Error('请选择小于 8 MiB 的图片。');
          const bitmap = await createImageBitmap(picture).catch(() => { throw new Error('无法读取这张图片。'); });
          const scale = Math.min(1, 128 / Math.max(bitmap.width, bitmap.height));
          const canvas = document.createElement('canvas');
          canvas.width = Math.max(1, Math.round(bitmap.width * scale));
          canvas.height = Math.max(1, Math.round(bitmap.height * scale));
          canvas.getContext('2d').drawImage(bitmap, 0, 0, canvas.width, canvas.height);
          bitmap.close();
          data.set('image', canvas.toDataURL('image/png'));
        }
        const result = await post(iconForm.action, data);
        if (!result.ok) throw new Error(result.message);
        announceChange();
        location.reload();
      } catch (failure) { error.textContent = failure.message; }
      finally {
        busy = false;
        fileInput.value = '';
        buttons.forEach((field) => { field.disabled = false; });
      }
    }
    all('[data-icon-tab]', iconForm).forEach((tab) => tab.addEventListener('click', () => {
      all('[data-icon-tab]', iconForm).forEach((button) => button.setAttribute('aria-pressed', String(button === tab)));
      all('[data-icon-panel]', iconForm).forEach((panel) => { panel.hidden = panel.dataset.iconPanel !== tab.dataset.iconTab; });
    }));
    all('[data-set-icon]', iconForm).forEach((button) => button.addEventListener('click', () => setIcon(button.dataset.setIcon)));
    one('[data-icon-search]', iconForm).addEventListener('input', (event) => {
      all('[data-icon-search-value]', iconForm).forEach((button) => { button.hidden = !button.dataset.iconSearchValue.toLowerCase().includes(event.target.value.trim().toLowerCase()); });
    });
    fileInput.addEventListener('change', () => { if (fileInput.files[0]) setIcon('upload', fileInput.files[0]); });
  }

  const relevantPage = !one('[data-provider-connection-form]');
  if (relevantPage) {
    let polling = false;
    async function sync() {
      if (polling || pendingRefresh || document.hidden) return;
      polling = true;
      try {
        const response = await fetch(`${root}/status/snapshot`, {headers: {Accept: 'application/json'}, cache: 'no-store'});
        if (!response.ok || !response.headers.get('content-type')?.includes('application/json')) return;
        const {providers} = await response.json();
        const changed = rail.length !== Object.keys(providers).length || rail.some((row) => String(providers[row.dataset.railProvider]?.revision) !== row.dataset.revision);
        if (connection && !writing && providers[active]) markStale(providers[active].connection_version);
        if (changed && !editing() && !one('[data-inline-protocol-results] [data-protocol-check]:not([hidden])')) location.reload();
      } catch { /* Preserve the current view during a transient disconnect. */ }
      finally { polling = false; }
    }
    channel?.addEventListener('message', sync);
    window.addEventListener('focus', sync);
    window.setInterval(sync, 5000);
  }
})();

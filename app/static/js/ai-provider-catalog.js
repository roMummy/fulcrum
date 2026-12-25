(() => {
  const root = '/tenant/ai-providers';
  const post = (...args) => window.aiProviderWrite.post(...args);
  const announceChange = () => window.aiProviderWrite.announceChange();
  const applyRevision = (result) => {
    announceChange();
    const view = document.querySelector('[data-provider-overview]') ? 'view=all' : 'provider_id=' + result.provider_id;
    location.replace(root + '?' + view);
  };
  const resultKey = 'fulcrum-ai-provider-requests';
  let results = {};
  try {
    if (performance.getEntriesByType('navigation')[0]?.type === 'reload') sessionStorage.removeItem(resultKey);
    results = JSON.parse(sessionStorage.getItem(resultKey) || '{}');
  } catch { /* Some browsers disable session storage. */ }
  function paintResult(output, result) {
    if (!output || !result) return;
    output.dataset.state = result.state;
    output.textContent = result.message;
    output.title = new Date(result.time).toLocaleString('zh-CN');
  }
  const search = document.querySelector('[data-provider-search]');
  if (search) {
    const input = search.querySelector('input');
    const filter = search.querySelector('[data-provider-filter]');
    const list = document.getElementById('ai-provider-model-list');
    const rows = Array.from(list.children, (element) => ({
      element,
      name: `${element.querySelector('code').textContent} ${element.dataset.modelLabel || ''}`.toLowerCase(),
      sources: element.dataset.sources.trim().split(/\s+/),
    }));
    const count = document.querySelector('[data-provider-model-count]');
    const noMatch = document.querySelector('[data-provider-no-match]');
    const limit = document.querySelector('[data-series-limit]');
    const series = new Map();
    for (const row of rows) {
      const name = row.element.dataset.modelSeries;
      if (!series.has(name)) series.set(name, []);
      series.get(name).push(row);
    }
    const groups = [];
    let wasFiltering = false;
    if (series.size > 1 || rows.length > 30) {
      for (const [name, members] of series) {
        const wrapper = document.createElement('li');
        wrapper.className = 'ai-provider-series';
        const details = document.createElement('details');
        const header = document.createElement('summary');
        const groupRows = document.createElement('ul');
        groupRows.className = 'ai-provider-model-list';
        groupRows.append(...members.map(({element}) => element));
        details.open = rows.length <= 30;
        details.append(header, groupRows);
        wrapper.append(details);
        list.append(wrapper);
        groups.push({wrapper, details, header, name, members, open: details.open});
      }
    }

    function filterModels() {
      const query = input.value.trim().toLowerCase();
      const source = filter.value;
      const filtering = Boolean(query) || source !== 'all';
      let visibleCount = 0;
      rows.forEach(({element, name, sources}) => {
        const matches = name.includes(query) && (source === 'all' || sources.includes(source));
        if (matches) visibleCount += 1;
        element.hidden = !matches || visibleCount > 200;
      });
      groups.forEach((group) => {
        const total = group.members.filter(({element}) => !element.hidden).length;
        group.wrapper.hidden = total === 0;
        group.header.textContent = group.name + ' · ' + total;
        if (filtering && !wasFiltering) group.open = group.details.open;
        if (filtering) group.details.open = total > 0;
        else if (wasFiltering) group.details.open = group.open;
      });
      wasFiltering = filtering;
      limit.textContent = visibleCount > 200 ? '还有 ' + (visibleCount - 200) + ' 条，缩小搜索词' : '';
      list.hidden = visibleCount === 0;
      list.scrollTop = 0;
      noMatch.hidden = visibleCount !== 0;
      count.textContent = query || source !== 'all' ? `匹配 ${visibleCount} / ${rows.length}` : `${rows.length} 个模型`;
    }

    input.addEventListener('input', filterModels);
    filter.addEventListener('change', filterModels);
    filterModels();
    search.hidden = false;
  }

  const editor = document.getElementById('provider-model-editor');
  if (editor) {
    const form = editor.querySelector('form');
    const single = editor.querySelector('[data-model-single]');
    const bulk = editor.querySelector('[data-model-bulk]');
    const input = single.querySelector('input');
    const textarea = bulk.querySelector('textarea');
    const title = editor.querySelector('h2');
    const references = editor.querySelector('[data-model-references]');
    const error = editor.querySelector('[data-model-error]');
    document.querySelectorAll('[data-model-edit]').forEach((trigger) => {
      trigger.addEventListener('click', () => {
        const model = trigger.dataset.modelEdit;
        const editing = Boolean(model);
        const usage = trigger.dataset.modelReferences;
        form.elements.operation.value = editing ? 'edit' : 'add';
        form.elements.original.value = model;
        form.elements.revision.value = form.elements.revision.dataset.currentRevision;
        single.hidden = input.disabled = !editing;
        bulk.hidden = textarea.disabled = editing;
        input.value = model;
        textarea.value = '';
        references.hidden = !usage;
        if (usage) references.textContent = `当前引用：${usage}。如需更换实际使用的模型，请编辑对应配置。`;
        title.textContent = editing ? '编辑手动模型' : '添加手动模型';
        form.querySelector('[type="submit"]').textContent = editing ? '保存' : '添加';
        error.hidden = true;
        (editing ? input : textarea).focus();
      });
    });
    if (editor.hasAttribute('data-reopen')) {
      editor.showModal();
      (input.disabled ? textarea : input).focus();
      editor.addEventListener('close', () => document.querySelector('[data-model-edit=""]')?.focus(), {once: true});
    }
  }

  const connection = document.querySelector('[data-provider-connection-form]');
  const presets = Array.from(document.querySelectorAll('[data-provider-preset]'));
  const presetSearch = document.querySelector('[data-preset-search]');
  presets.forEach((link) => {
    link.addEventListener('click', (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      document.querySelector('[data-provider-preset][aria-current]')?.removeAttribute('aria-current');
      link.setAttribute('aria-current', 'true');
      if (connection.elements.api_base.value !== link.dataset.base) {
        connection.elements.api_key.value = '';
      }
      connection.elements.template.value = link.dataset.providerPreset;
      connection.elements.name.value = link.dataset.name;
      connection.elements.api_base.value = link.dataset.base;
      connection.elements.protocol.value = link.dataset.protocol;
      connection.elements.protocol.dispatchEvent(new Event('change', {bubbles: true}));
      (link.dataset.base ? connection.elements.api_key : connection.elements.name).focus();
    });
  });
  if (presetSearch) {
    const groups = document.querySelectorAll('[data-preset-group]');
    presetSearch.addEventListener('input', () => {
      const query = presetSearch.value.trim().toLowerCase();
      presets.forEach((link) => { link.hidden = !link.dataset.search.toLowerCase().includes(query); });
      groups.forEach((group) => { group.hidden = !group.querySelector('[data-provider-preset]:not([hidden])'); });
      document.querySelector('[data-preset-no-results]').hidden = presets.some((link) => !link.hidden);
    });
    presetSearch.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' && !event.isComposing) presets.find((link) => !link.hidden)?.click();
    });
  }

  const modelSettings = document.querySelector('[data-model-options-form]');
  if (modelSettings) {
    const modal = modelSettings.closest('dialog');
    const error = modelSettings.querySelector('[data-model-options-error]');
    const headerRows = modelSettings.querySelector('[data-model-header-rows]');
    const headerTemplate = modelSettings.querySelector('[data-model-header-template]');
    const addHeader = modelSettings.querySelector('[data-model-header-add]');
    let savedHeaders = [];
    let openTrigger;
    let saving = false;
    let originListeners;

    function appendHeader(savedName = '') {
      const row = headerTemplate.content.firstElementChild.cloneNode(true);
      const [name, value] = row.querySelectorAll('input');
      const remove = row.querySelector('button');
      if (savedName) {
        name.value = savedName;
        name.readOnly = true;
        value.placeholder = '已设置，留空保留原值';
        value.setAttribute('aria-label', `${savedName} 请求头值`);
        remove.setAttribute('aria-label', `移除请求头 ${savedName}`);
      }
      remove.addEventListener('click', () => { row.remove(); addHeader.focus(); });
      headerRows.append(row);
      return name;
    }

    function headerChanges() {
      const changes = new Map(savedHeaders.map((name) => [name, null]));
      const names = new Set();
      for (const row of headerRows.children) {
        const [name, value] = row.querySelectorAll('input');
        const key = name.value.trim().toLowerCase();
        const raw = value.value.trim();
        if (!key && !raw && !name.readOnly) continue;
        if (!key || names.has(key)) {
          name.focus();
          throw new Error('请为每个请求头填写名称和值，名称不能重复。');
        }
        if (!raw && !name.readOnly) {
          value.focus();
          throw new Error('请为请求头填写值。');
        }
        names.add(key);
        if (raw) changes.set(key, raw);
        else changes.delete(key);
      }
      return Array.from(changes);
    }

    addHeader.addEventListener('click', () => appendHeader().focus());
    document.addEventListener('click', (event) => {
      const button = event.target.closest('[data-provider-model-settings]');
      if (!button) return;
      openTrigger = button;
      const options = JSON.parse(button.dataset.providerModelSettings);
      const source = JSON.parse(button.dataset.modelSource || '{}');
      const revision = modelSettings.elements.revision.value;
      modelSettings.reset();
      modelSettings.elements.revision.value = revision;
      modelSettings.querySelector('details').open = false;
      error.textContent = '';
      if (button.dataset.settingsProvider) {
        modelSettings.action = root + '/' + button.dataset.settingsProvider + '/model-options';
        modelSettings.elements.revision.value = button.dataset.settingsRevision;
        modal.showModal();
      }
      modelSettings.elements.model.value = button.dataset.modelId;
      originListeners?.abort();
      originListeners = new AbortController();
      modelSettings.querySelectorAll('[data-model-origin]').forEach((node) => node.remove());
      for (const name of ['label', 'series', 'context', 'max_output', 'vision', 'supports_reasoning', 'reasoning', 'price_input', 'price_output', 'compact_mode', 'compact_value']) {
        const field = modelSettings.elements.namedItem(name);
        function fill(value) {
          if (field.type === 'checkbox') field.checked = Boolean(value);
          else field.value = value ?? (name === 'compact_mode' ? 'global' : '');
          if (field.tagName === 'SELECT') field.dispatchEvent(new Event('change', {bubbles: true}));
        }
        fill(options[name]);
        if (!Object.hasOwn(source, name)) continue;
        const restore = document.createElement('button');
        restore.type = 'button';
        restore.className = 'btn btn-small btn-ghost';
        restore.textContent = '恢复来源值';
        const label = field.closest('label');
        restore.setAttribute('aria-label', '恢复' + label.querySelector('span').textContent + '来源值');
        const note = document.createElement('small');
        note.className = 'section-meta ai-provider-origin';
        note.dataset.modelOrigin = '';
        const value = source[name];
        note.append('来源 ' + (typeof value === 'boolean' ? (value ? '是' : '否') : value ?? '未知'), restore);
        label.append(note);
        const update = () => { restore.hidden = field.type === 'checkbox' ? field.checked === value : field.value === String(value ?? ''); };
        field.addEventListener('input', update, {signal: originListeners.signal});
        restore.addEventListener('click', () => { fill(value); update(); field.focus(); });
        update();
      }
      savedHeaders = JSON.parse(button.dataset.modelHeaders);
      headerRows.replaceChildren();
      savedHeaders.forEach(appendHeader);
      queueMicrotask(() => modelSettings.elements.namedItem('label').focus());
    });
    modal.addEventListener('close', () => { originListeners?.abort(); openTrigger?.focus(); });
    modal.addEventListener('cancel', (event) => { if (saving) event.preventDefault(); });
    modelSettings.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (saving) return;
      error.textContent = '';
      const data = new FormData(modelSettings, event.submitter);
      if (data.get('operation') !== 'restore') {
        try {
          const changes = headerChanges();
          if (changes.length) data.set('header_delta', JSON.stringify(changes));
        }
        catch (failure) { error.textContent = failure.message; return; }
      }
      saving = true;
      const result = await post(modelSettings.action, data);
      saving = false;
      if (result.ok) applyRevision(result);
      else error.textContent = result.message;
    });
  }

  const modelManager = document.querySelector('[data-model-manager]');
  if (modelManager) {
    const rows = Array.from(modelManager.querySelectorAll('[data-candidate]'));
    const input = modelManager.querySelector('[data-manager-search]');
    const error = modelManager.querySelector('[data-manager-error]');
    let saving = false;
    function searchRows() {
      const query = input?.value.trim().toLowerCase() || '';
      let matches = 0;
      rows.forEach((row) => {
        const found = (row.dataset.candidate + ' ' + row.dataset.candidateName).toLowerCase().includes(query);
        row.hidden = !found || ++matches > 200;
      });
      modelManager.querySelectorAll('[data-manager-series]').forEach((group) => { group.hidden = !group.querySelector('[data-candidate]:not([hidden])'); });
      const limit = modelManager.querySelector('[data-candidate-limit]');
      if (limit) limit.textContent = matches > 200 ? '还有 ' + (matches - 200) + ' 条，缩小搜索词' : !matches ? '未找到匹配的模型。' : '';
    }
    input?.addEventListener('input', searchRows);
    searchRows();
    modelManager.closest('dialog').addEventListener('close', () => { modelManager.reset(); error.textContent = ''; searchRows(); });
    modelManager.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (saving) return;
      saving = true;
      const affected = rows.filter((row) => {
        const checkbox = row.querySelector('input');
        return checkbox.defaultChecked && !checkbox.checked && row.dataset.candidateReferences;
      });
      if (affected.length && !await window.appDialog.confirm({title: '移除已引用模型', tone: 'danger',
        points: affected.map((row) => row.dataset.candidate + ' · ' + row.dataset.candidateReferences),
        message: '对应配置将无法调用这些模型。', confirmText: '确认移除'})) { saving = false; return; }
      const data = new FormData(modelManager);
      data.delete('selected');
      const changes = rows.map((row) => row.querySelector('input'))
        .filter((field) => field.defaultChecked !== field.checked).map((field) => [field.value, field.checked]);
      data.set('selection_delta', JSON.stringify(Object.fromEntries(changes)));
      const result = await post(modelManager.action, data);
      saving = false;
      if (result.ok) applyRevision(result);
      else error.textContent = result.message;
    });
  }
  const followForm = document.querySelector('[data-follow-source]');
  followForm?.addEventListener('change', async () => {
    const field = followForm.elements.follow_source;
    const data = new FormData(followForm);
    field.disabled = true;
    const result = await post(followForm.action, data);
    field.disabled = false;
    if (result.ok) applyRevision(result);
    else {
      field.checked = !field.checked;
      document.querySelector('[data-provider-batch-status]').textContent = result.message;
    }
  });

  const overviewSearch = document.querySelector('[data-overview-search]');
  if (overviewSearch) {
    const groups = Array.from(document.querySelectorAll('[data-overview-group]'));
    function renderGroup(group, query, available) {
      const host = group.querySelector('[data-overview-host]');
      const template = group.querySelector('template');
      const matches = Array.from(template.content.querySelectorAll('[data-overview-model]')).filter((row) =>
        group.querySelector('summary strong').textContent.toLowerCase().includes(query) || row.textContent.toLowerCase().includes(query));
      host.replaceChildren();
      if (group.open) {
        const list = template.content.querySelector('ul').cloneNode(false);
        for (const row of matches.slice(0, Math.max(0, available))) {
          const item = row.cloneNode(true);
          paintResult(item.querySelector('[data-model-saved-result]'), results[item.dataset.checkKey]);
          list.append(item);
        }
        host.append(list);
      }
      return matches.length;
    }
    groups.forEach((group) => group.addEventListener('toggle', () => {
      if (!overviewSearch.value.trim()) renderGroup(group, '', 200);
    }));
    overviewSearch.addEventListener('input', () => {
      const query = overviewSearch.value.trim().toLowerCase();
      let matches = 0;
      groups.forEach((group) => {
        group.open = Boolean(query);
        const size = renderGroup(group, query, 200 - matches);
        group.hidden = Boolean(query) && (!size || matches >= 200);
        matches += size;
      });
      document.querySelector('[data-overview-no-results]').hidden = !query || matches > 0;
      document.querySelector('[data-overview-limit]').textContent = query && matches > 200 ? '还有 ' + (matches - 200) + ' 条，缩小搜索词' : '';
    });
  }
  const pendingChecks = new Map();
  const status = document.querySelector('[data-provider-batch-status]');
  const spoken = document.querySelector('[data-provider-batch-announcement]');
  function updateRail() {
    for (const row of document.querySelectorAll('[data-rail-provider]')) {
      const badge = row.querySelector('[data-rail-status]');
      if (badge.dataset.missing) continue;
      const failed = Object.entries(results).some(([key, value]) => key.startsWith(row.dataset.railProvider + ':') && value.state === 'error');
      badge.textContent = failed ? '!' : row.dataset.modelCount;
      badge.title = failed ? '有模型检测失败' : '';
    }
  }
  function remember(row, state, message) {
    if (!row) return;
    results[row.dataset.checkKey] = {state, message, time: Date.now()};
    const latest = Object.entries(results).sort((first, second) => second[1].time - first[1].time).slice(0, 500);
    try { sessionStorage.setItem(resultKey, JSON.stringify(Object.fromEntries(latest))); } catch { /* Visible during this page visit. */ }
  }
  async function runCheck(form, batchSignal) {
    if (pendingChecks.has(form) || batchSignal?.aborted) return;
    const output = document.getElementById(form.dataset.providerCheck);
    const button = form.querySelector('[type="submit"]');
    const row = form.closest('[data-check-key]');
    const detail = row?.querySelector('[data-model-failure]');
    const idleLabel = button.textContent;
    const idleName = button.getAttribute('aria-label');
    const controller = new AbortController();
    const stop = () => controller.abort();
    batchSignal?.addEventListener('abort', stop, {once: true});
    pendingChecks.set(form, controller);
    button.textContent = '取消检测';
    button.setAttribute('aria-busy', 'true');
    if (idleName) button.setAttribute('aria-label', idleName.replace('测试', '取消检测'));
    output.dataset.state = 'pending';
    output.textContent = '正在检测…';
    if (detail) detail.hidden = true;
    const data = new FormData(form);
    if (form.hasAttribute('data-batch-check') && batchSignal) data.set('listed_only', 'on');
    try {
      const result = await post(form.action, data, controller.signal);
      if (!result.ok && row && !result.attempted) {
        if (status) status.textContent = result.message;
        output.textContent = '';
        paintResult(output, results[row.dataset.checkKey]);
        return;
      }
      output.dataset.state = result.ok ? 'success' : 'error';
      output.textContent = result.message;
      if (detail && !result.ok) {
        detail.hidden = false;
        detail.querySelector('p').textContent = [result.path, result.snippet].filter(Boolean).join(' · ') || result.message;
      }
      remember(row, output.dataset.state, output.textContent);
    } catch {
      output.dataset.state = 'unknown';
      output.textContent = '结果未知，请求可能已经发出。';
      remember(row, output.dataset.state, output.textContent);
    } finally {
      paintResult(output, results[row?.dataset.checkKey]);
      updateRail();
      button.textContent = idleLabel;
      button.removeAttribute('aria-busy');
      if (idleName) button.setAttribute('aria-label', idleName);
      batchSignal?.removeEventListener('abort', stop);
      pendingChecks.delete(form);
    }
  }
  for (const form of document.querySelectorAll('[data-provider-check]')) {
    const row = form.closest('[data-check-key]');
    paintResult(document.getElementById(form.dataset.providerCheck), results[row?.dataset.checkKey]);
    row?.querySelector('[data-retry-model]')?.addEventListener('click', () => runCheck(form));
    form.addEventListener('submit', (event) => {
      event.preventDefault();
      if (pendingChecks.has(form)) pendingChecks.get(form).abort();
      else runCheck(form);
    });
  }
  updateRail();
  window.addEventListener('pagehide', () => {
    for (const [form, controller] of pendingChecks) {
      remember(form.closest('[data-check-key]'), 'unknown', '结果未知，请求可能已经发出。');
      controller.abort();
    }
  });
  const batch = document.querySelector('[data-provider-batch]');
  if (batch) {
    let pending = null;
    let confirming = false;
    batch.addEventListener('click', async () => {
      if (pending) { pending.abort(); return; }
      if (confirming) return;
      const forms = Array.from(document.querySelectorAll('[data-batch-check]')).filter((form) => !pendingChecks.has(form));
      if (!forms.length) return;
      if (forms.length > 20) {
        confirming = true;
        const name = document.querySelector('[data-provider-name]')?.textContent.trim() || '当前服务商';
        const accepted = await window.appDialog.confirm({title: '检测 ' + name + ' 的全部模型',
          message: '共 ' + forms.length + ' 个模型，最多同时检测 4 个。每个模型发一次真实请求，可能产生费用。', confirmText: '开始检测'});
        confirming = false;
        batch.focus();
        if (!accepted) return;
      }
      pending = new AbortController();
      const signal = pending.signal;
      batch.textContent = '取消检测';
      batch.setAttribute('aria-busy', 'true');
      spoken.textContent = '开始检测模型';
      let completed = 0;
      let index = 0;
      const progress = () => { status.textContent = '已检 ' + completed + ' / 共 ' + forms.length; };
      progress();
      async function next() {
        while (!signal.aborted && index < forms.length) {
          await runCheck(forms[index++], signal);
          if (!signal.aborted) { completed += 1; progress(); }
        }
      }
      await Promise.all(Array.from({length: Math.min(forms.length, 4)}, next));
      status.textContent = signal.aborted ? '已取消，已检 ' + completed + ' / 共 ' + forms.length : '检测完成，共 ' + completed + ' 个模型';
      spoken.textContent = status.textContent;
      batch.textContent = '检测全部';
      batch.removeAttribute('aria-busy');
      pending = null;
    });
  }
})();

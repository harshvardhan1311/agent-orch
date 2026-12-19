(() => {
  'use strict';

  const C = window.OrchComp;
  const $ = (id) => document.getElementById(id);
  const qa = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const LAYOUT_KEY = 'agent-orch-split-v2';
  const THEME_KEY = 'agent-orch-theme-v1';
  const STEPS = ['Clarify', 'Plan', 'Dispatch', 'Review', 'Final'];
  const DEMO_PARAM = new URLSearchParams(window.location.search).get('demo') || '';
  const DEMO_MODE_PARAM = new URLSearchParams(window.location.search).get('mode') || '';
  const IS_DEMO = ['1', 'split', 'race', 'final', 'final_split', 'final_race', 'optimizer', 'optimizer_questions', 'reliability'].includes(DEMO_PARAM);

  let _orchToken = '';
  (function bootstrapOrchToken() {
    try {
      const h = String(window.location.hash || '');
      const m = h.match(/(?:^#|&)token=([^&]+)/);
      if (m && m[1]) {
        _orchToken = decodeURIComponent(m[1]);
        try { sessionStorage.setItem('orch_api_token', _orchToken); } catch (_) {}
        const cleanUrl = window.location.pathname + window.location.search;
        try { window.history.replaceState(null, '', cleanUrl); } catch (_) {}
      } else {
        try { _orchToken = sessionStorage.getItem('orch_api_token') || ''; } catch (_) {}
      }
    } catch (_) {}
  })();

  const app = {
    state: null,
    outputTab: 'final',
    maximizedAgentId: null,
    swappedIntoA3: null,
    expandedSubtasks: {},
    addingTaskFor: {},
    userPausedScroll: {},
    unreadBrainCount: 0,
    drawerOpen: false,
    es: null,
    reconnectDelay: 1000,
    reconnectTimer: 0,
    elapsedTimer: 0,
    busy: false,
    runStatusReason: '',
    atMatches: [],
    atIndex: 0,
    atTokenStart: -1,
    confirmCallback: null,
    optimizerExpanded: false,
    optimizerView: 'optimized',
    optimizerEditing: false,
    optimizerAnswers: {},
    lastOptimizerRunId: '',
  };

  function lsGet(key) {
    try { return window.localStorage.getItem(key); } catch (_) { return null; }
  }

  function lsSet(key, val) {
    try { window.localStorage.setItem(key, val); } catch (_) {}
  }

  function isValidStateObj(obj, requireSeq = true) {
    if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return false;
    if (typeof obj.cwd !== 'string' || !Array.isArray(obj.agents)) return false;
    if (!obj.brain || typeof obj.brain !== 'object' || !obj.output || typeof obj.output !== 'object') return false;
    if (requireSeq && typeof obj.state_seq !== 'number') return false;
    return true;
  }

  function adoptPostState(nextState, opts = {}) {
    if (!isValidStateObj(nextState, !opts.allowReset)) return false;
    const cur = app.state;
    if (!opts.allowReset && cur && typeof cur.state_seq === 'number' && typeof nextState.state_seq === 'number') {
      const curSeq = Number(cur.state_seq);
      const nextSeq = Number(nextState.state_seq);
      if (nextSeq < curSeq) return false;
      if (cur.cwd === nextState.cwd && cur.run_id === nextState.run_id && nextSeq === curSeq) return false;
    }
    app.state = nextState;
    return true;
  }

  function isStaleSse(d) {
    return Boolean(app.state && d && typeof d.state_seq === 'number' && Number(d.state_seq) < Number(app.state.state_seq || 0));
  }

  function noteSseSeq(d) {
    if (app.state && d && typeof d.state_seq === 'number' && d.state_seq > Number(app.state.state_seq || 0)) {
      app.state.state_seq = d.state_seq;
    }
  }

  function getTabId() {
    try {
      let id = window.sessionStorage.getItem('orch_tab_id');
      if (!id) {
        id = (window.crypto && typeof window.crypto.randomUUID === 'function')
          ? window.crypto.randomUUID()
          : `tab-${Math.random().toString(36).slice(2)}-${Date.now()}`;
        window.sessionStorage.setItem('orch_tab_id', id);
      }
      return id;
    } catch (_) {
      return 'tab-default';
    }
  }

  function isLockedByOtherTab(st) {
    if (!st) return false;
    const activeRun = ['Clarifying', 'Planning', 'Running', 'Comparing'].includes(st.run_state);
    const owner = String(st.controller_tab_id || '').trim();
    return Boolean(activeRun && owner && owner !== getTabId());
  }

  function arrayBufferToBase64(buf) {
    const bytes = new Uint8Array(buf);
    const chunk = 0x8000;
    const parts = [];
    for (let i = 0; i < bytes.length; i += chunk) {
      parts.push(String.fromCharCode.apply(null, bytes.subarray(i, i + chunk)));
    }
    return window.btoa(parts.join(''));
  }

  function redactText(text) {
    return String(text || '')
      .replace(/-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----/g, '[REDACTED PRIVATE KEY]')
      .replace(/(AIza[0-9A-Za-z_-]{20,}|sk-(?:proj-|ant-|live-|test-)?[0-9A-Za-z_-]{16,}|nvapi-[0-9A-Za-z_-]{16,}|Bearer\s+[0-9A-Za-z._~+/=-]+|(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}|github_pat_[0-9A-Za-z_]{20,}|(?:AKIA|ASIA)[0-9A-Z]{16})/g, '[REDACTED]')
      .replace(/\b([A-Za-z0-9_]*(?:KEY|TOKEN|PASSWORD|PASSWD|SECRET))\s*([=:])\s*(?!\[REDACTED\])(?:(["'])([^"'\r\n]+)\3|([^\s"'`,;()\r\n]{3,}))/gi, '$1$2$3[REDACTED]$3');
  }

  function toast(msg, opts) {
    const container = $('toast-container');
    if (!container) return;
    while (container.children.length >= 5) {
      container.firstElementChild?.remove();
    }
    const el = C.make('div', 'toast');
    el.setAttribute('role', 'status');
    const txt = C.make('span', 'toast-text', redactText(msg || ''));
    el.appendChild(txt);

    let timer = 0;
    let remaining = Number((opts && opts.duration) ? opts.duration : 8000);
    let startedAt = Date.now();

    const dismiss = () => {
      window.clearTimeout(timer);
      el.remove();
      document.body.classList.toggle('has-toast', container.children.length > 0);
    };
    const scheduleTimer = (ms) => {
      window.clearTimeout(timer);
      startedAt = Date.now();
      timer = window.setTimeout(dismiss, Math.max(200, ms));
    };

    if (opts && typeof opts.onUndo === 'function') {
      const undoBtn = C.make('button', 'btn btn-xs btn-primary toast-undo-btn', 'Undo');
      undoBtn.type = 'button';
      undoBtn.dataset.toastUndo = 'true';
      undoBtn.addEventListener('click', async () => {
        undoBtn.disabled = true;
        try {
          await opts.onUndo();
          dismiss();
        } catch (err) {
          undoBtn.disabled = false;
          showError(err.message, 'Undo expired');
        }
      });
      el.appendChild(undoBtn);
    }

    el.addEventListener('mouseenter', () => {
      remaining = Math.max(200, remaining - (Date.now() - startedAt));
      window.clearTimeout(timer);
    });
    el.addEventListener('mouseleave', () => {
      scheduleTimer(remaining);
    });

    container.appendChild(el);
    document.body.classList.add('has-toast');
    scheduleTimer(remaining);
  }

  function _routeStateMode(url, payload) {
    const clean = String(url || '').split('?')[0];
    if (
      clean === '/api/project/init-git'
      || clean === '/api/context/upload'
      || /^\/api\/agents\/[^/]+\/restore$/.test(clean)
      || /^\/api\/agents\/[^/]+$/.test(clean)
      || clean === '/api/agents/restore'
    ) {
      return 'wrapped';
    }
    if (
      clean === '/api/models'
      || clean.startsWith('/api/fs/')
      || clean === '/api/project/remove-recent'
      || clean.startsWith('/api/output/apply')
      || clean === '/api/output/save'
      || clean === '/api/agent/add'
      || /^\/api\/agent\/[^/]+\/(rename|model|scope|subtask|timeout|verify-cmd)$/.test(clean)
      || (clean === '/api/brain/config' && payload && payload.action === 'handoff')
    ) {
      return 'none';
    }
    if (clean.startsWith('/api/')) return 'direct';
    return 'none';
  }

  async function apiJson(method, url, payload, triggerBtn, opts = {}) {
    if (triggerBtn) triggerBtn.disabled = true;
    try {
      const init = {
        method,
        headers: { Accept: 'application/json', 'X-Orch-Tab': getTabId() },
      };
      if (method !== 'GET' && _orchToken) {
        init.headers['X-Orch-Token'] = _orchToken;
      }
      if (payload !== undefined && method !== 'GET') {
        init.headers['Content-Type'] = 'application/json';
        init.body = JSON.stringify(payload || {});
      }
      const res = await fetch(url, init);
      const rawTxt = await res.text();
      let data = null;
      if (rawTxt) {
        try {
          data = JSON.parse(rawTxt);
        } catch (_) {
          if (!res.ok) {
            throw Object.assign(new Error(`Request failed (${res.status})`), { status: res.status, data: {} });
          }
          throw Object.assign(new Error('Malformed server response (invalid JSON)'), { status: res.status, data: null });
        }
      } else {
        data = res.ok ? null : {};
      }
      if (!res.ok) {
        const errObj = (data && typeof data === 'object' && !Array.isArray(data)) ? data : {};
        throw Object.assign(new Error(redactText(errObj.error || `Request failed (${res.status})`)), { status: res.status, data: errObj });
      }
      if (!data || typeof data !== 'object' || Array.isArray(data)) {
        throw new Error('Malformed server response');
      }
      const stateMode = opts.stateMode || _routeStateMode(url, payload);
      if (stateMode === 'direct') {
        if (!isValidStateObj(data, !opts.allowReset)) {
          throw new Error('Malformed state response from server');
        }
        adoptPostState(data, opts);
      } else if (stateMode === 'wrapped') {
        if (!isValidStateObj(data.state, !opts.allowReset)) {
          throw new Error('Malformed state response from server');
        }
        adoptPostState(data.state, opts);
      }
      return data;
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  const postJson = (url, payload, btn, opts) => apiJson('POST', url, payload, btn, opts);
  const deleteJson = (url, btn, opts) => apiJson('DELETE', url, undefined, btn, opts);
  const getJson = (url, opts) => apiJson('GET', url, undefined, undefined, opts);

  function showError(msg, nextAction) {
    const safeMsg = redactText(msg);
    toast(nextAction ? `${safeMsg} — ${nextAction}` : safeMsg, { duration: 4500 });
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (n < 1024) return `${n}B`;
    return `${(n / 1024).toFixed(1)}KB`;
  }

  // ---------- Theme & Splitters ----------
  function applyTheme(theme) {
    const root = document.documentElement;
    if (theme === 'light' || theme === 'dark') {
      root.setAttribute('data-theme', theme);
      lsSet(THEME_KEY, theme);
    } else {
      const prefersLight = window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches;
      root.setAttribute('data-theme', prefersLight ? 'light' : 'dark');
    }
  }

  function applyLayoutSizes(sizes) {
    const grid = $('workspace-grid');
    if (!grid) return;
    const col1 = Math.max(20, Math.min(50, Number(sizes.col1) || 34.5));
    const col2 = Math.max(20, Math.min(50, Number(sizes.col2) || 34.5));
    const col3 = Math.max(22, 100 - col1 - col2);
    const row1 = Math.max(25, Math.min(75, Number(sizes.row1) || 50));
    const row2 = 100 - row1;
    grid.style.setProperty('--col-left', `${col1}fr`);
    grid.style.setProperty('--col-mid', `${col2}fr`);
    grid.style.setProperty('--col-brain', `${col3}fr`);
    grid.style.setProperty('--row-top', `${row1}fr`);
    grid.style.setProperty('--row-bot', `${row2}fr`);
  }

  function initGapSplitters() {
    let sizes = { col1: 34.5, col2: 34.5, row1: 50 };
    const raw = lsGet(LAYOUT_KEY);
    if (raw) {
      try {
        const obj = JSON.parse(raw);
        if (obj && typeof obj === 'object') sizes = Object.assign(sizes, obj);
      } catch (_) {}
    }
    applyLayoutSizes(sizes);

    const grid = $('workspace-grid');
    if (!grid) return;
    let dragging = null;

    grid.addEventListener('pointerdown', (e) => {
      if (e.target !== grid || window.innerWidth < 1100) return;
      const a1 = $('slot-a1')?.getBoundingClientRect();
      const a2 = $('slot-a2')?.getBoundingClientRect();
      if (!a1 || !a2) return;
      if (Math.abs(e.clientX - a2.right) <= 10) dragging = 'col1';
      else if (Math.abs(e.clientX - a1.right) <= 10) dragging = 'col2';
      else if (Math.abs(e.clientY - a2.bottom) <= 10) dragging = 'row1';
      if (dragging) {
        e.preventDefault();
        grid.setPointerCapture(e.pointerId);
      }
    });

    grid.addEventListener('pointermove', (e) => {
      if (window.innerWidth < 1100) return;
      if (!dragging) {
        if (e.target === grid) {
          const a1 = $('slot-a1')?.getBoundingClientRect();
          const a2 = $('slot-a2')?.getBoundingClientRect();
          if (a1 && a2 && (Math.abs(e.clientX - a2.right) <= 10 || Math.abs(e.clientX - a1.right) <= 10)) {
            grid.style.cursor = 'col-resize';
          } else if (a2 && Math.abs(e.clientY - a2.bottom) <= 10) {
            grid.style.cursor = 'row-resize';
          } else {
            grid.style.cursor = '';
          }
        } else {
          grid.style.cursor = '';
        }
        return;
      }
      const rect = grid.getBoundingClientRect();
      if (dragging === 'col1') {
        sizes.col1 = Math.max(22, Math.min(48, +(((e.clientX - rect.left) / rect.width) * 100).toFixed(1)));
      } else if (dragging === 'col2') {
        const tot = ((e.clientX - rect.left) / rect.width) * 100;
        sizes.col2 = Math.max(22, Math.min(72 - sizes.col1, +(tot - sizes.col1).toFixed(1)));
      } else if (dragging === 'row1') {
        sizes.row1 = Math.max(28, Math.min(72, +(((e.clientY - rect.top) / rect.height) * 100).toFixed(1)));
      }
      applyLayoutSizes(sizes);
    });

    grid.addEventListener('pointerup', () => {
      if (dragging) {
        dragging = null;
        grid.style.cursor = '';
        lsSet(LAYOUT_KEY, JSON.stringify(sizes));
      }
    });
  }

  // ---------- Model Dropdown Helper ----------
  function populateModelSelect(sel, selected, includeAuto) {
    if (!sel || !app.state) return;
    C.clearEl(sel);
    const models = app.state.models || {};
    const avail = models.available || [];
    const presets = (models.presets && (models.presets.fast || []).concat(models.presets.reasoning || [])) || [];
    const seen = new Set();

    if (includeAuto) {
      const autoOpt = C.make('option', '', 'Auto');
      autoOpt.value = 'Auto';
      sel.appendChild(autoOpt);
      seen.add('Auto');
    }

    const addGroup = (label, list) => {
      const items = list.filter((m) => m && !seen.has(m));
      if (!items.length) return;
      const grp = document.createElement('optgroup');
      grp.label = label;
      items.forEach((m) => {
        seen.add(m);
        const opt = C.make('option', '', C.shortModelName(m));
        opt.value = m;
        opt.title = m;
        grp.appendChild(opt);
      });
      sel.appendChild(grp);
    };

    if (selected && !seen.has(selected) && !presets.includes(selected) && !avail.includes(selected)) {
      addGroup('Selected', [selected]);
    }
    addGroup('Presets', presets);
    addGroup('Discovered Models', avail);
    sel.value = selected || (includeAuto ? 'Auto' : (presets[0] || avail[0] || ''));
    sel.title = sel.value;
  }

  // ---------- Modals: Confirm, Dir Browser, File Picker, Handoff ----------
  function openConfirmModal(title, desc, okLabel, onConfirm) {
    $('confirm-modal-title').textContent = title;
    $('confirm-modal-desc').textContent = desc;
    const okBtn = $('confirm-ok-btn');
    okBtn.textContent = okLabel || 'Confirm';
    app.confirmCallback = onConfirm;
    $('confirm-modal').hidden = false;
    okBtn.focus();
  }

  function closeConfirmModal() {
    $('confirm-modal').hidden = true;
    app.confirmCallback = null;
  }

  function closeDirModal() {
    $('dir-modal').hidden = true;
    C.clearEl($('dir-modal-body'));
  }

  async function openDirModal(initialPath) {
    const modal = $('dir-modal');
    const body = $('dir-modal-body');
    C.clearEl(body);
    modal.hidden = false;

    const pathRow = C.make('div', 'dir-path-row');
    const pathInput = C.make('input', 'modal-input');
    pathInput.type = 'text';
    pathInput.placeholder = 'Enter absolute path (e.g. C:\\Users\\...\\project)';
    pathInput.setAttribute('aria-label', 'Project absolute directory path');
    pathInput.value = initialPath || app.state?.cwd || '';

    const goBtn = C.make('button', 'btn btn-sm', 'Browse');
    goBtn.type = 'button';
    const openBtn = C.make('button', 'btn btn-sm btn-primary', 'Open');
    openBtn.type = 'button';

    pathRow.appendChild(pathInput);
    pathRow.appendChild(goBtn);
    pathRow.appendChild(openBtn);
    body.appendChild(pathRow);

    const statusRow = C.make('div', 'pane-head-left');
    const crumbsRow = C.make('div', 'dir-crumbs');
    const folderList = C.make('div', 'dir-list');
    const recentHdr = C.make('strong', '', 'Recent directories');
    const recentList = C.make('div', 'dir-list');

    body.appendChild(statusRow);
    body.appendChild(crumbsRow);
    body.appendChild(folderList);
    body.appendChild(recentHdr);
    body.appendChild(recentList);

    async function loadDir(targetPath) {
      C.clearEl(statusRow);
      statusRow.appendChild(C.make('span', 'fs-meta', 'Checking directory...'));
      try {
        const data = await getJson(`/api/fs/browse?path=${encodeURIComponent(targetPath || '')}`);
        pathInput.value = data.path || targetPath || '';
        C.clearEl(statusRow);
        if (!data.exists || !data.is_dir || !data.readable) {
          statusRow.appendChild(C.makeStatusChip('fail', data.error || 'Invalid directory'));
          openBtn.disabled = true;
        } else {
          openBtn.disabled = Boolean(data.is_home);
          if (data.is_home) {
            statusRow.appendChild(C.makeStatusChip('warn', 'Home folder (choose a subfolder)'));
          } else {
            statusRow.appendChild(C.makeStatusChip(data.is_git_repo ? 'ok' : 'warn', data.is_git_repo ? 'Git repo' : 'Not a git repo (copy sandbox)'));
          }
          if (!data.is_git_repo && !data.is_home) {
            const initBtn = C.make('button', 'btn btn-xs btn-primary', 'Initialize git');
            initBtn.type = 'button';
            initBtn.addEventListener('click', async () => {
              try {
                await postJson('/api/project/init-git', { cwd: data.path }, initBtn);
                renderAll();
                toast('Initialized git repository');
                loadDir(data.path);
              } catch (err) {
                showError(err.message, 'Check git installation');
              }
            });
            statusRow.appendChild(initBtn);
          }
        }

        C.clearEl(crumbsRow);
        (data.drives || []).forEach((drv) => {
          const dBtn = C.make('button', 'btn btn-xs', drv);
          dBtn.type = 'button';
          dBtn.addEventListener('click', () => loadDir(drv));
          crumbsRow.appendChild(dBtn);
        });
        (data.breadcrumbs || []).forEach((bc) => {
          const bBtn = C.make('button', 'btn btn-xs', bc.name);
          bBtn.type = 'button';
          bBtn.addEventListener('click', () => loadDir(bc.path));
          crumbsRow.appendChild(bBtn);
        });

        C.clearEl(folderList);
        if (data.parent) {
          const upRow = C.make('div', 'dir-row');
          const upBtn = C.make('button', 'btn btn-xs', '.. (Parent folder)');
          upBtn.type = 'button';
          upBtn.addEventListener('click', () => loadDir(data.parent));
          upRow.appendChild(upBtn);
          folderList.appendChild(upRow);
        }
        if (!(data.folders || []).length) {
          folderList.appendChild(C.make('div', 'dir-row', 'No subdirectories'));
        } else {
          data.folders.forEach((f) => {
            const row = C.make('div', 'dir-row');
            const left = C.make('div', 'fs-row-left');
            const openSub = C.make('button', 'btn btn-xs', f.name);
            openSub.type = 'button';
            openSub.addEventListener('click', () => loadDir(f.path));
            left.appendChild(openSub);
            if (f.is_git_repo) left.appendChild(C.make('span', 'pill', 'git'));
            const pick = C.make('button', 'btn btn-xs btn-primary', 'Select');
            pick.type = 'button';
            pick.addEventListener('click', () => switchProject(f.path, pick));
            row.appendChild(left);
            row.appendChild(pick);
            folderList.appendChild(row);
          });
        }
      } catch (err) {
        C.clearEl(statusRow);
        statusRow.appendChild(C.makeStatusChip('fail', err.message));
      }
    }

    function renderRecent() {
      C.clearEl(recentList);
      const list = app.state?.projects || [];
      if (!list.length) {
        recentList.appendChild(C.make('div', 'dir-row', 'No recent directories'));
        return;
      }
      list.forEach((p) => {
        const row = C.make('div', 'dir-row');
        const lbl = C.make('span', 'fs-name mono', p.path);
        lbl.title = p.path;
        const btns = C.make('div', 'btn-row');
        const op = C.make('button', 'btn btn-xs', 'Open');
        op.type = 'button';
        op.addEventListener('click', () => switchProject(p.path, op));
        const rem = C.make('button', 'btn btn-xs', 'Remove from list');
        rem.type = 'button';
        rem.title = 'Remove from recent list (never deletes files on disk)';
        rem.addEventListener('click', async () => {
          try {
            const res = await postJson('/api/project/remove-recent', { cwd: p.path }, rem);
            app.state.projects = res.projects || [];
            renderTopbar();
            renderRecent();
            toast('Removed from recent list (files untouched)');
          } catch (err) {
            showError(err.message);
          }
        });
        btns.appendChild(op);
        btns.appendChild(rem);
        row.appendChild(lbl);
        row.appendChild(btns);
        recentList.appendChild(row);
      });
    }

    async function switchProject(targetPath, btn) {
      try {
        await postJson('/api/project', { cwd: targetPath }, btn);
        closeDirModal();
        renderAll();
        toast(`Switched project to ${app.state?.project_name || ''}`);
      } catch (err) {
        showError(err.message, 'Check path permissions');
      }
    }

    goBtn.addEventListener('click', () => loadDir(pathInput.value));
    openBtn.addEventListener('click', () => switchProject(pathInput.value, openBtn));
    pathInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); loadDir(pathInput.value); }
    });

    renderRecent();
    await loadDir(pathInput.value);
    pathInput.focus();
  }

  function closeFsPicker() {
    $('fs-picker-modal').hidden = true;
    C.clearEl($('fs-picker-body'));
  }

  async function openFsPicker(opts) {
    const modal = $('fs-picker-modal');
    const body = $('fs-picker-body');
    $('fs-picker-title').textContent = opts.title || 'Select Workspace Files';
    C.clearEl(body);
    modal.hidden = false;

    const selected = new Set(opts.initial || []);
    let curRelDir = '';

    const searchRow = C.make('div', 'fs-search-row');
    const searchInput = C.make('input', 'modal-input');
    searchInput.type = 'text';
    searchInput.placeholder = 'Filter files by name...';
    searchInput.setAttribute('aria-label', 'Filter workspace files');
    searchRow.appendChild(searchInput);
    body.appendChild(searchRow);

    const crumbs = C.make('div', 'dir-crumbs');
    const tree = C.make('div', 'fs-tree');
    const foot = C.make('div', 'pane-head-left');
    foot.style.justifyContent = 'space-between';
    const countSpan = C.make('span', 'fs-meta', `${selected.size} selected`);
    const saveBtn = C.make('button', 'btn btn-sm btn-primary', opts.confirmLabel || 'Apply');
    saveBtn.type = 'button';
    foot.appendChild(countSpan);
    foot.appendChild(saveBtn);

    body.appendChild(crumbs);
    body.appendChild(tree);
    body.appendChild(foot);

    function updateCount() {
      countSpan.textContent = `${selected.size} selected`;
    }

    async function loadTree(relDir, query) {
      curRelDir = relDir || '';
      C.clearEl(tree);
      tree.appendChild(C.make('div', 'fs-row', 'Loading...'));
      try {
        const data = await getJson(`/api/fs/tree?path=${encodeURIComponent(curRelDir)}&q=${encodeURIComponent(query || '')}`);
        C.clearEl(crumbs);
        const rootBtn = C.make('button', 'btn btn-xs', app.state?.project_name || 'root');
        rootBtn.type = 'button';
        rootBtn.addEventListener('click', () => loadTree('', searchInput.value));
        crumbs.appendChild(rootBtn);
        if (curRelDir && !query) {
          const parts = curRelDir.split('/').filter(Boolean);
          let acc = '';
          parts.forEach((p) => {
            acc = acc ? `${acc}/${p}` : p;
            const target = acc;
            const b = C.make('button', 'btn btn-xs', p);
            b.type = 'button';
            b.addEventListener('click', () => loadTree(target, ''));
            crumbs.appendChild(b);
          });
        }

        C.clearEl(tree);
        const items = data.items || [];
        if (!items.length) {
          tree.appendChild(C.make('div', 'fs-row', 'No matching files or folders'));
          return;
        }
        items.forEach((item) => {
          const row = C.make('div', 'fs-row');
          const left = C.make('div', 'fs-row-left');
          const cb = C.make('input', '');
          cb.type = 'checkbox';
          cb.checked = selected.has(item.path);
          cb.disabled = Boolean(item.excluded || item.binary);
          cb.setAttribute('aria-label', `Select ${item.path}`);
          cb.addEventListener('change', () => {
            if (cb.checked) selected.add(item.path);
            else selected.delete(item.path);
            updateCount();
          });
          left.appendChild(cb);

          if (item.kind === 'dir' && !item.excluded) {
            const dirBtn = C.make('button', 'btn btn-xs', `${item.name}/`);
            dirBtn.type = 'button';
            dirBtn.addEventListener('click', () => {
              searchInput.value = '';
              loadTree(item.path, '');
            });
            left.appendChild(dirBtn);
          } else {
            const nameSpan = C.make('span', 'fs-name mono', query ? item.path : item.name);
            nameSpan.title = item.path;
            left.appendChild(nameSpan);
          }

          const right = C.make('div', 'pane-head-left');
          if (item.excluded) {
            right.appendChild(C.make('span', 'fs-excluded', 'excluded'));
          } else if (item.binary) {
            right.appendChild(C.make('span', 'fs-meta', 'binary'));
          } else if (item.kind === 'file') {
            right.appendChild(C.make('span', 'fs-meta', `${formatBytes(item.size)} · ~${item.approx_tokens}t`));
          }

          row.appendChild(left);
          row.appendChild(right);
          tree.appendChild(row);
        });
      } catch (err) {
        C.clearEl(tree);
        tree.appendChild(C.make('div', 'fs-row', err.message));
      }
    }

    let timer = 0;
    searchInput.addEventListener('input', () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => loadTree(curRelDir, searchInput.value.trim()), 150);
    });

    saveBtn.addEventListener('click', async () => {
      await opts.onConfirm(Array.from(selected), saveBtn);
      closeFsPicker();
    });

    await loadTree('', '');
    searchInput.focus();
  }

  function openHandoffModal(title, desc, summaryText) {
    $('handoff-modal-title').textContent = title || 'Antigravity Handoff';
    $('handoff-modal-desc').textContent = desc || '';
    $('handoff-summary-pre').textContent = summaryText || '';
    $('handoff-modal').hidden = false;
    $('handoff-copy-btn').focus();
  }

  function closeHandoffModal() {
    $('handoff-modal').hidden = true;
  }

  // ---------- Rendering: Top Bar ----------
  function renderTopbar() {
    const st = app.state;
    if (!st) return;

    const projSel = $('project-select');
    const lockedOther = isLockedByOtherTab(st);
    if (projSel) {
      C.clearEl(projSel);
      const list = st.projects || [];
      if (!list.length && !st.cwd) {
        const emptyOpt = C.make('option', '', 'No project selected');
        emptyOpt.value = '';
        projSel.appendChild(emptyOpt);
      }
      list.forEach((p) => {
        const opt = C.make('option', '', p.name);
        opt.value = p.path;
        projSel.appendChild(opt);
      });
      const addOpt = C.make('option', '', 'Add directory...');
      addOpt.value = '__add__';
      projSel.appendChild(addOpt);
      projSel.value = st.cwd || '';
      projSel.title = lockedOther ? 'Workspace is controlled by another tab' : (st.cwd || st.project_name || 'Select project directory');
      projSel.disabled = lockedOther;
    }

    const runChip = $('run-state-chip');
    const runTxt = $('run-state-text');
    if (runChip && runTxt) {
      const hasAgentFail = (st.agents || []).some((a) => ['fail', 'error', 'timeout', 'blocked'].includes(a.status));
      const hasConflict = Boolean((st.comp_result?.conflicts || []).some((c) => !c.resolution)) || st.comp_result?.overall === 'NEEDS ATTENTION';
      const hasCompFail = Boolean(hasConflict || st.comp_result?.overall === 'FAIL' || st.comp_result?.tamper_detected || st.comp_result?.tripwire_detected);
      const revErr = String(st.brain?.review_error || '').trim();
      const sysBannerErr = Boolean(st.banner_error && !st.banner_error.agent_id && !hasCompFail && !hasAgentFail);
      const sysError = Boolean(revErr || sysBannerErr || (st.run_state === 'Error' && !hasAgentFail && !hasCompFail && !st.banner_error?.agent_id));
      let label = st.run_state || 'Idle';
      let kind = C.statusKind(label);
      let reason = '';
      if (sysError) {
        label = 'Error';
        kind = 'fail';
        reason = revErr || st.banner_error?.reason || 'System failure occurred.';
      } else if (st.run_state === 'Needs attention' || (st.run_state === 'Error' && (hasAgentFail || hasCompFail))) {
        label = 'Needs attention';
        kind = 'warn';
        reason = st.banner_error?.reason || st.comp_result?.summary || 'One or more workers or conflicts need attention.';
      }
      app.runStatusReason = reason;
      runChip.setAttribute('data-kind', kind);
      runChip.setAttribute('aria-label', reason ? `${label}: ${reason}` : `Run status: ${label}`);
      const oldIcon = runChip.querySelector('svg');
      if (oldIcon) oldIcon.replaceWith(C.statusIcon(kind));
      runTxt.textContent = label;
      runChip.title = reason || label;
      runChip.classList.toggle('is-clickable', Boolean(reason));
    }

    const elChip = $('run-elapsed-chip');
    if (elChip) {
      const limSec = Number(st.limits?.max_total_run_sec || 1800);
      const started = Number(st.run_started_at || 0);
      const activeRun = ['Clarifying', 'Planning', 'Running', 'Comparing'].includes(st.run_state);
      if (started && activeRun) {
        const elapsed = Math.max(0, Math.round((Date.now() / 1000) - started));
        elChip.textContent = `${elapsed}s / ${limSec}s`;
        elChip.hidden = false;
      } else {
        elChip.textContent = `0s / ${limSec}s`;
        elChip.hidden = true;
      }
    }

    const cbChip = $('callback-err-chip');
    if (cbChip) {
      const cbCnt = Number(st.callback_errors || 0);
      if (cbCnt > 0) {
        cbChip.hidden = false;
        cbChip.textContent = `Callbacks: ${cbCnt} err`;
        cbChip.title = `${cbCnt} background callback error(s) were caught and logged.`;
      } else {
        cbChip.hidden = true;
        cbChip.textContent = '';
      }
    }

    const degChip = $('degraded-chip');
    if (degChip) {
      const degList = Array.isArray(st.degraded) ? st.degraded : [];
      const degCnt = Number(st.degraded_count ?? degList.length);
      if (degCnt > 0) {
        degChip.hidden = false;
        degChip.textContent = `Degraded (${degCnt})`;
        degChip.title = degList.map((d) => `[${d.source || 'system'}] ${d.message || ''}`).join('\n') || `${degCnt} degraded fallback(s) recorded`;
        degChip.classList.add('is-clickable');
      } else {
        degChip.hidden = true;
        degChip.textContent = '';
        degChip.classList.remove('is-clickable');
      }
    }

    const link = (st.brain && st.brain.link) || {};
    const linkChip = $('brain-link-chip');
    const linkTxt = $('brain-link-text');
    if (linkChip && linkTxt) {
      const linked = Boolean(link.available);
      const kind = linked ? 'ok' : (link.fallback ? 'fallback' : 'idle');
      linkChip.setAttribute('data-kind', kind);
      const oldIcon = linkChip.querySelector('svg');
      if (oldIcon) oldIcon.replaceWith(C.statusIcon(kind));
      linkTxt.textContent = linked ? 'Antigravity: handoff only' : 'Standalone';
      linkChip.title = link.reason || '';
    }

    const splitBtn = $('comp-split-btn');
    const raceBtn = $('comp-race-btn');
    if (splitBtn && raceBtn) {
      const isRace = st.comp_mode === 'race';
      splitBtn.classList.toggle('is-active', !isRace);
      splitBtn.setAttribute('aria-pressed', !isRace ? 'true' : 'false');
      raceBtn.classList.toggle('is-active', isRace);
      raceBtn.setAttribute('aria-pressed', isRace ? 'true' : 'false');
    }

    const stopAllBtn = $('stop-all-btn');
    if (stopAllBtn) {
      const busy = ['Clarifying', 'Planning', 'Running', 'Comparing'].includes(st.run_state);
      stopAllBtn.disabled = !busy;
    }

    const badge = $('brain-unread-badge');
    if (badge) {
      badge.hidden = app.unreadBrainCount <= 0;
      badge.textContent = String(app.unreadBrainCount);
    }

    const grid = $('workspace-grid');
    if (grid) {
      qa('.pane', grid).forEach((el) => el.classList.remove('needs-attention'));
      const att = st.attention_pane;
      if (att === 'brain') $('pane-brain')?.classList.add('needs-attention');
      else if (att === 'output') $('pane-output')?.classList.add('needs-attention');
      else {
        const ag = (st.agents || []).find((a) => a.id === att);
        const s = ag ? (ag.slot || ag.index) : null;
        if (s === 1) $('slot-a1')?.classList.add('needs-attention');
        else if (s === 2) $('slot-a2')?.classList.add('needs-attention');
        else if (s === 3 || ag) $('slot-a3')?.classList.add('needs-attention');
      }
    }
  }

  // ---------- Plan Overlap Helper ----------
  function computePlanOverlaps(rows) {
    const byId = {};
    rows.forEach((r) => {
      const k = r.agent_id || r.id;
      if (k) byId[k] = r;
    });
    const ancestors = (id, seen) => {
      const acc = new Set(seen || []);
      const row = byId[id];
      if (!row) return acc;
      (row.depends_on || []).forEach((d) => {
        if (!acc.has(d)) {
          acc.add(d);
          ancestors(d, acc).forEach((x) => acc.add(x));
        }
      });
      return acc;
    };
    const pathOverlap = (a, b) => {
      const pa = String(a || '').replace(/^\.\//, '').replace(/\/+$/, '');
      const pb = String(b || '').replace(/^\.\//, '').replace(/\/+$/, '');
      return pa && pb && (pa === pb || pa.startsWith(`${pb}/`) || pb.startsWith(`${pa}/`));
    };
    const hits = [];
    for (let i = 0; i < rows.length; i += 1) {
      const ra = rows[i];
      const aid = ra.agent_id || ra.id;
      const fa = (ra.target_files || []).filter(Boolean);
      if (!aid || !fa.length) continue;
      const ancA = ancestors(aid);
      for (let j = i + 1; j < rows.length; j += 1) {
        const rb = rows[j];
        const bid = rb.agent_id || rb.id;
        const fb = (rb.target_files || []).filter(Boolean);
        if (!bid || !fb.length) continue;
        if (ancA.has(bid) || ancestors(bid).has(aid)) continue;
        const shared = [];
        fa.forEach((a) => fb.forEach((b) => { if (pathOverlap(a, b) && !shared.includes(a)) shared.push(a); }));
        if (shared.length) {
          hits.push({ agent_a: aid, agent_b: bid, title_a: ra.title || aid, title_b: rb.title || bid, files: shared });
        }
      }
    }
    return hits;
  }

  // ---------- Rendering: Brain Pane & Prompt Optimizer ----------
  function formatPlannerInputClient(opt) {
    if (!opt) return '';
    const status = String(opt.status || 'skipped');
    const base = String(opt.effective_prompt || opt.optimized_prompt || '').trim();
    const parts = base ? [base] : [];
    const clar = String(opt.clarifications_text || '').trim();
    if (clar) parts.push(`Clarifications:\n${clar}`);
    if (status === 'done' || status === 'repaired') {
      const val = (opt.validation || []).map((v) => String(v || '').trim()).filter(Boolean);
      if (val.length) parts.push(`Acceptance criteria:\n${val.slice(0, 8).map((v) => `- ${v}`).join('\n')}`);
      const tf = (opt.target_files || []).map((t) => String(t || '').trim()).filter(Boolean);
      if (tf.length) parts.push(`Target file hints: ${tf.slice(0, 10).join(', ')}`);
    }
    return redactText(parts.join('\n\n'));
  }

  function optimizerStatusInfo(opt) {
    const status = String((opt && opt.status) || 'idle');
    const reason = String((opt && opt.reason) || '').trim();
    if (status === 'done') return { label: 'Optimized', kind: 'ok' };
    if (status === 'repaired') {
      const r = /repaired/i.test(reason) ? reason.replace(/^./, (c) => c.toUpperCase()) : 'Repaired';
      return { label: r, kind: 'warn' };
    }
    if (status === 'passthrough') return { label: 'Passthrough', kind: 'idle' };
    if (status === 'rejected') return { label: 'Rejected', kind: 'warn' };
    if (status === 'failed') return { label: 'Failed', kind: 'fail' };
    if (status === 'running') return { label: 'Optimizing...', kind: 'running' };
    if (status === 'skipped') {
      const clean = reason.replace(/^Optimizer skipped:\s*/i, '');
      return { label: clean ? `Skipped: ${clean}` : 'Skipped', kind: 'idle' };
    }
    return { label: status, kind: 'idle' };
  }

  function buildOptimizerCardEl(opt, b, st, lockedOther) {
    const det = document.createElement('details');
    det.id = 'brain-optimizer-card';
    det.className = 'optimizer-card';
    det.open = Boolean(app.optimizerExpanded || app.optimizerEditing);
    det.addEventListener('toggle', () => {
      app.optimizerExpanded = det.open;
    });

    const sum = document.createElement('summary');
    sum.className = 'opt-summary';
    const left = C.make('span', 'opt-summary-left');
    left.appendChild(C.make('strong', '', 'Prompt optimizer'));
    const sInfo = optimizerStatusInfo(opt);
    const chip = C.make('span', 'status-chip', sInfo.label);
    chip.setAttribute('data-kind', sInfo.kind);
    chip.title = opt.reason || sInfo.label;
    left.appendChild(chip);

    const right = C.make('span', 'opt-summary-right');
    const origTok = Number(opt.original_tokens || 0);
    const optTok = Number(opt.optimized_tokens || origTok || 0);
    if (origTok > 0) {
      const tokEl = C.make('span', 'mono fs-meta', `~${origTok.toLocaleString()} -> ~${optTok.toLocaleString()} tok`);
      tokEl.title = 'Estimated tokens (original -> planner input)';
      right.appendChild(tokEl);
    }
    if (opt.complexity && !['idle', 'skipped', 'running'].includes(opt.status)) {
      const cPill = C.make('span', 'pill', opt.complexity);
      cPill.title = `Estimated complexity: ${opt.complexity}`;
      right.appendChild(cPill);
    }
    sum.appendChild(left);
    sum.appendChild(right);
    det.appendChild(sum);

    const body = C.make('div', 'opt-body');
    const engText = opt.engine || (opt.model ? `Optimizer (model ${opt.model})` : '');
    if (engText || opt.reason) {
      const metaRow = C.make('div', 'btn-row');
      if (engText) {
        const eng = C.make('span', 'pill msg-engine', engText);
        eng.title = engText;
        metaRow.appendChild(eng);
      }
      if (opt.reason) {
        const rEl = C.make('span', 'fs-meta', redactText(opt.reason));
        metaRow.appendChild(rEl);
      }
      body.appendChild(metaRow);
    }

    const addSection = (title, value) => {
      if (Array.isArray(value)) {
        const clean = value.map((x) => redactText(String(x || '').trim())).filter(Boolean);
        if (!clean.length) return;
        const sec = C.make('div', 'opt-sec');
        sec.appendChild(C.make('strong', '', title));
        const ul = document.createElement('ul');
        ul.className = 'opt-list';
        clean.forEach((item) => ul.appendChild(C.make('li', '', item)));
        sec.appendChild(ul);
        body.appendChild(sec);
      } else if (String(value || '').trim()) {
        const sec = C.make('div', 'opt-sec');
        sec.appendChild(C.make('strong', '', title));
        sec.appendChild(C.make('div', '', redactText(String(value).trim())));
        body.appendChild(sec);
      }
    };

    addSection('Objective', opt.objective);
    addSection('Constraints', opt.constraints);
    addSection('Assumptions', opt.assumptions);
    addSection('Missing info', opt.unresolved);
    addSection('Acceptance criteria', opt.validation);

    if (opt.status !== 'running') {
      const vHead = C.make('div', 'opt-viewer-head');
      vHead.appendChild(C.make('strong', '', 'Planner input'));
      const seg = C.make('div', 'seg-group');
      seg.setAttribute('role', 'group');
      seg.setAttribute('aria-label', 'Prompt view mode');
      const pre = C.make('pre', 'pre-block opt-preview-pre');
      pre.id = 'opt-preview-pre';

      const viewText = (mode) => {
        if (mode === 'original') return redactText(b.original_prompt || b.active_prompt || '(empty)');
        if (mode === 'diff') return redactText(opt.diff || 'No diff (original used verbatim).');
        return formatPlannerInputClient(opt) || redactText(b.original_prompt || '(empty)');
      };

      const views = [
        { id: 'optimized', label: 'Optimized' },
        { id: 'original', label: 'Original' },
        { id: 'diff', label: 'Diff' },
      ];
      views.forEach((v) => {
        const bTab = C.make('button', 'seg-btn seg-xs' + (app.optimizerView === v.id ? ' is-active' : ''), v.label);
        bTab.id = `opt-tab-${v.id}`;
        bTab.type = 'button';
        bTab.setAttribute('aria-pressed', app.optimizerView === v.id ? 'true' : 'false');
        bTab.addEventListener('click', () => {
          app.optimizerView = v.id;
          qa('.seg-btn', seg).forEach((x) => {
            const on = x.id === bTab.id;
            x.classList.toggle('is-active', on);
            x.setAttribute('aria-pressed', on ? 'true' : 'false');
          });
          pre.textContent = viewText(v.id);
        });
        seg.appendChild(bTab);
      });
      vHead.appendChild(seg);
      body.appendChild(vHead);
      pre.textContent = viewText(app.optimizerView);
      body.appendChild(pre);
    }

    const canReplan = (
      !['Running', 'Comparing'].includes(st.run_state)
      && !['Dispatch', 'Review', 'Final'].includes(b.stage)
      && !(st.agents || []).some((a) => a.status && a.status !== 'idle')
      && opt.status !== 'running'
    );
    if (canReplan && b.original_prompt) {
      if (app.optimizerEditing) {
        const editBox = C.make('div', 'editable-box opt-edit-box', opt.effective_prompt || opt.optimized_prompt || b.original_prompt || '');
        editBox.id = 'opt-edit-box';
        editBox.contentEditable = lockedOther ? 'false' : 'true';
        editBox.setAttribute('role', 'textbox');
        editBox.setAttribute('aria-label', 'Edit optimized prompt');
        body.appendChild(editBox);

        const eRow = C.make('div', 'btn-row');
        const saveBtn = C.make('button', 'btn btn-xs btn-primary', 'Re-plan with edit');
        saveBtn.id = 'opt-replan-save-btn';
        saveBtn.type = 'button';
        saveBtn.disabled = lockedOther;
        saveBtn.addEventListener('click', async () => {
          const txt = (editBox.textContent || '').trim();
          if (!txt) { showError('Edited prompt cannot be empty'); return; }
          try {
            app.optimizerEditing = false;
            await postJson('/api/optimizer/replan', { prompt: txt }, saveBtn);
            renderAll();
            toast('Re-planning from edited prompt...');
          } catch (err) { showError(err.message); }
        });
        const cancelBtn = C.make('button', 'btn btn-xs', 'Cancel');
        cancelBtn.id = 'opt-replan-cancel-btn';
        cancelBtn.type = 'button';
        cancelBtn.addEventListener('click', () => {
          app.optimizerEditing = false;
          renderBrainPane();
        });
        eRow.appendChild(saveBtn);
        eRow.appendChild(cancelBtn);
        body.appendChild(eRow);
      } else {
        const actRow = C.make('div', 'btn-row');
        const useOrigBtn = C.make('button', 'btn btn-xs', 'Use original instead');
        useOrigBtn.id = 'opt-use-orig-btn';
        useOrigBtn.type = 'button';
        useOrigBtn.disabled = lockedOther;
        useOrigBtn.title = 'Re-run Brain planner with the raw unmodified prompt';
        useOrigBtn.addEventListener('click', async () => {
          try {
            await postJson('/api/optimizer/replan', { use_original: true }, useOrigBtn);
            renderAll();
            toast('Re-planning from original prompt...');
          } catch (err) { showError(err.message); }
        });
        const editOptBtn = C.make('button', 'btn btn-xs', 'Edit optimized prompt');
        editOptBtn.id = 'opt-edit-btn';
        editOptBtn.type = 'button';
        editOptBtn.disabled = lockedOther;
        editOptBtn.addEventListener('click', () => {
          app.optimizerEditing = true;
          app.optimizerExpanded = true;
          renderBrainPane();
          $('opt-edit-box')?.focus();
        });
        actRow.appendChild(useOrigBtn);
        actRow.appendChild(editOptBtn);
        body.appendChild(actRow);
      }
    }

    det.appendChild(body);
    return det;
  }

  function renderBrainPane() {
    const st = app.state;
    if (!st) return;
    const b = st.brain || {};
    const link = b.link || {};

    if (st.run_id && st.run_id !== app.lastOptimizerRunId) {
      app.lastOptimizerRunId = st.run_id;
      app.optimizerAnswers = {};
      app.optimizerEditing = false;
    }

    const modeSel = $('brain-mode-select');
    if (modeSel) {
      modeSel.value = b.adapter_pref || 'auto';
      modeSel.title = modeSel.options[modeSel.selectedIndex]?.text || modeSel.value;
    }
    const modSel = $('brain-model-select');
    if (modSel) populateModelSelect(modSel, b.model, false);

    const opt = b.optimizer || {};
    const isOptimizing = opt.status === 'running' || b.review_status === 'Optimizing...';
    const hasAgentFail = (st.agents || []).some((a) => ['fail', 'error', 'timeout', 'blocked'].includes(a.status));
    const hasConflict = Boolean((st.comp_result?.conflicts || []).some((c) => !c.resolution)) || st.comp_result?.overall === 'NEEDS ATTENTION';
    const revErr = String(b.review_error || '').trim();
    const hasIssues = Boolean(hasAgentFail || hasConflict || revErr || st.run_state === 'Error' || st.run_state === 'Needs attention' || (st.comp_result && st.comp_result.overall !== 'PASS'));
    const activeIdx = Math.max(0, STEPS.indexOf(b.stage || 'Clarify'));
    qa('#brain-stepper .step-item').forEach((li, idx) => {
      const finishedFinal = activeIdx === 4;
      const doneClean = idx < activeIdx || (finishedFinal && !hasIssues && st.run_state === 'Done' && idx <= activeIdx);
      const issuesFinal = finishedFinal && hasIssues && idx === 4;
      li.classList.toggle('is-done', doneClean);
      li.classList.toggle('is-issues', issuesFinal);
      li.classList.toggle('is-active', idx === activeIdx && !doneClean && !issuesFinal);
      if (idx === 0) {
        li.textContent = (isOptimizing && activeIdx === 0) ? 'Optimizing...' : 'Clarify';
        li.title = (isOptimizing && activeIdx === 0) ? 'Clarify — Optimizing prompt...' : 'Clarify';
      } else if (idx === 4) {
        li.textContent = issuesFinal ? 'Finished with issues' : 'Final';
        li.title = issuesFinal ? 'Finished with issues — review Outcome card and agent actions' : 'Final';
      }
    });

    const statusTxt = $('brain-status-text');
    const resendBtn = $('brain-resend-btn');
    const autoRetrySw = $('auto-retry-switch');
    const autoApproveSw = $('auto-approve-switch');
    if (statusTxt) {
      const rStat = b.review_status || st.run_state || 'Idle';
      statusTxt.textContent = rStat;
      statusTxt.title = rStat;
      statusTxt.classList.toggle('is-error', Boolean(b.review_error));
    }
    if (resendBtn) {
      resendBtn.hidden = !b.review_error;
    }

    const lockedOther = isLockedByOtherTab(st);
    if (autoApproveSw) {
      const on = Boolean(st.auto_approve);
      autoApproveSw.setAttribute('aria-checked', on ? 'true' : 'false');
      autoApproveSw.disabled = lockedOther;
      const pill = autoApproveSw.querySelector('.switch-pill');
      if (pill) pill.textContent = on ? 'On' : 'Off';
    }
    if (autoRetrySw) {
      const on = Boolean(st.auto_retry);
      autoRetrySw.setAttribute('aria-checked', on ? 'true' : 'false');
      autoRetrySw.disabled = lockedOther;
      const pill = autoRetrySw.querySelector('.switch-pill');
      if (pill) pill.textContent = on ? 'On' : 'Off';
    }
    const curOptMode = String(st.optimizer_mode || opt.mode || 'auto').toLowerCase();
    qa('[data-opt-mode]').forEach((btn) => {
      const on = btn.getAttribute('data-opt-mode') === curOptMode;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-pressed', on ? 'true' : 'false');
      btn.disabled = lockedOther;
    });
    const td = st.timeout_defaults || {};
    const syncSelVal = (selEl, val, fallback) => {
      if (!selEl) return;
      const vStr = String(val !== undefined && val !== null ? val : fallback);
      if (!Array.from(selEl.options).some((o) => o.value === vStr)) {
        const extra = C.make('option', '', `${vStr}s`);
        extra.value = vStr;
        selEl.appendChild(extra);
      }
      selEl.value = vStr;
      selEl.disabled = lockedOther;
    };
    syncSelVal($('set-timeout-fast'), td.fast, 240);
    syncSelVal($('set-timeout-reasoning'), td.reasoning, 900);
    syncSelVal($('set-timeout-idle'), td.idle_timeout_sec, 120);
    const rpSel = $('set-resume-partial');
    if (rpSel) {
      rpSel.value = String(st.resume_partial || 'ask');
      rpSel.disabled = lockedOther;
    }

    const tiersListEl = $('settings-tiers-list');
    const limitsLineEl = $('settings-limits-line');
    const saveOvBtn = $('save-brain-override-btn');
    if (saveOvBtn) saveOvBtn.disabled = lockedOther;
    if (tiersListEl) {
      C.clearEl(tiersListEl);
      const mInfo = st.models || {};
      const tiers = mInfo.tiers || {};
      const sources = mInfo.tier_sources || {};
      ['brain', 'fast', 'reasoning', 'optimizer'].forEach((tKey) => {
        const val = tiers[tKey] || '';
        const src = sources[tKey] || 'config.yaml';
        if (!val) return;
        const row = C.make('div', 'settings-tier-item');
        row.title = `${tKey}: ${val} (${src})`;
        const lbl = C.make('span', 'settings-tier-name', `${tKey}: ${C.shortModelName(val)}`);
        const badge = C.make('span', `src-badge ${src === 'UI override' ? 'src-override' : 'src-cfg'}`, src);
        row.appendChild(lbl);
        row.appendChild(badge);
        tiersListEl.appendChild(row);
      });
    }
    if (limitsLineEl) {
      const lim = (st.models && st.models.limits) || st.limits || {};
      const par = lim.max_parallel_agents || 3;
      const ret = lim.max_retries !== undefined ? lim.max_retries : 2;
      const runS = lim.max_total_run_sec || 1800;
      limitsLineEl.textContent = `Limits: ${par} parallel · ${ret} retries · ${runS}s max`;
      limitsLineEl.title = `max_parallel_agents=${par}, max_retries=${ret}, max_total_run_sec=${runS}`;
    }

    const tabBanner = $('second-tab-banner');
    if (tabBanner) tabBanner.hidden = !lockedOther;
    const composerIn = $('brain-input');
    const composerSend = $('brain-send-btn');
    if (composerIn) composerIn.readOnly = lockedOther;
    if (composerSend) composerSend.disabled = lockedOther;

    const fbBanner = $('brain-fallback-banner');
    const fbReason = $('brain-fallback-reason');
    if (fbBanner && fbReason) {
      const showFallback = !link.available;
      fbBanner.hidden = !showFallback;
      if (showFallback) {
        fbReason.textContent = `${link.reason || 'Link unavailable'} — using ${b.model || 'Standalone model'}`;
      }
    }

    const buildMessageEl = (m) => {
      if (m.kind === 'comp_report' && m.comp_report) {
        const det = document.createElement('details');
        det.className = 'comp-report-card';
        const sum = document.createElement('summary');
        const rep = m.comp_report;
        sum.appendChild(C.make('span', '', `comp_report · ${String(rep.mode || 'split').toUpperCase()} (${rep.overall || 'FAIL'})`));
        sum.appendChild(C.make('span', 'fs-meta', m.ts || ''));
        det.appendChild(sum);
        const body = C.make('div', 'comp-report-body');
        body.appendChild(C.make('div', '', rep.summary || ''));
        (rep.candidates || []).forEach((c) => {
          const fkNote = (!c.verify_passed && c.failure_kind) ? ` [${c.failure_kind}]` : '';
          body.appendChild(C.make('div', 'mono', `• ${c.name}: ${c.verify_passed ? 'PASS' : 'FAIL'}${fkNote} (${c.lines})`));
        });
        if ((rep.risks || []).length) {
          body.appendChild(C.make('div', '', `Risks: ${rep.risks.join('; ')}`));
        }
        det.appendChild(body);
        return det;
      }
      const card = C.make('div', `msg msg-${m.sender || 'brain'}`);
      const who = m.sender === 'user' ? 'You' : (m.sender === 'system' ? 'Notice' : 'Brain');
      const metaRow = C.make('div', 'msg-meta');
      metaRow.appendChild(C.make('span', '', `${who} · ${m.ts || ''}`));
      if (m.engine) {
        const eng = C.make('span', 'pill msg-engine', m.engine);
        eng.title = `Engine: ${m.engine}`;
        metaRow.appendChild(eng);
      }
      card.appendChild(metaRow);
      if (m.sender === 'brain') {
        const mdWrap = C.make('div', '');
        C.renderMarkdown(mdWrap, redactText(m.text || ''));
        card.appendChild(mdWrap);
      } else {
        card.appendChild(C.make('div', '', redactText(m.text || '')));
      }
      return card;
    };

    const msgBox = $('brain-messages');
    if (msgBox) {
      const prevOptDet = $('brain-optimizer-card');
      if (prevOptDet) app.optimizerExpanded = Boolean(prevOptDet.open);
      C.clearEl(msgBox);
      const showOptCard = Boolean(opt && opt.status && opt.status !== 'idle');
      let optInserted = false;
      const rawMsgs = b.messages || [];
      if (!rawMsgs.length && !showOptCard) {
        const welcome = C.make('div', 'msg msg-brain');
        welcome.appendChild(C.make('div', 'msg-meta', 'Brain'));
        welcome.appendChild(C.make('div', '', 'Describe a coding goal below, attach context files (+ Add / @ / drop), and approve the plan.'));
        msgBox.appendChild(welcome);
      } else {
        let maxGrp = 1;
        rawMsgs.forEach((m) => {
          const g = Number(m.attempt_group || 0);
          if (g > maxGrp) maxGrp = g;
        });
        const oldGroups = {};
        rawMsgs.forEach((m) => {
          const g = Number(m.attempt_group || 0);
          if (g > 0 && g < maxGrp && (m.kind === 'comp_report' || m.kind === 'review' || m.kind === 'info' || m.kind === 'banner')) {
            if (!oldGroups[g]) {
              const detG = document.createElement('details');
              detG.className = 'attempt-group-det';
              detG.appendChild(C.make('summary', '', `Attempt ${g} (earlier report & review)`));
              const bodyG = C.make('div', 'attempt-group-body');
              detG.appendChild(bodyG);
              oldGroups[g] = bodyG;
              msgBox.appendChild(detG);
            }
            oldGroups[g].appendChild(buildMessageEl(m));
            return;
          }
          msgBox.appendChild(buildMessageEl(m));
          if (showOptCard && !optInserted && m.sender === 'user') {
            msgBox.appendChild(buildOptimizerCardEl(opt, b, st, lockedOther));
            optInserted = true;
          }
        });
        if (showOptCard && !optInserted) {
          msgBox.appendChild(buildOptimizerCardEl(opt, b, st, lockedOther));
        }
      }
    }

    const hintWrap = $('brain-optimizer-hints');
    if (hintWrap) {
      C.clearEl(hintWrap);
      const showHint = Boolean(opt && ['done', 'repaired', 'passthrough'].includes(opt.status) && opt.hints);
      hintWrap.hidden = !showHint;
      if (showHint) {
        const sugMode = opt.hints.suggested_mode === 'race' ? 'race' : 'split';
        const modeLbl = sugMode === 'race' ? 'Race' : 'Split';
        const secN = Math.max(1, Number(opt.hints.suggested_sections || 1));
        const hBtn = C.make('button', 'btn btn-xs opt-hint-chip', `Suggested: ${modeLbl} (${secN} section${secN === 1 ? '' : 's'})`);
        hBtn.id = 'opt-hint-mode-btn';
        hBtn.type = 'button';
        const busyRun = ['Running', 'Comparing'].includes(st.run_state) || ['Dispatch', 'Review', 'Final'].includes(b.stage);
        hBtn.disabled = lockedOther || busyRun;
        hBtn.title = `Click to switch comparison mode to ${modeLbl} (advisory hint only)`;
        hBtn.addEventListener('click', async () => {
          try {
            await postJson('/api/comp/mode', { mode: sugMode }, hBtn);
            renderTopbar();
            renderOutput();
            toast(`Switched mode to ${modeLbl}`);
          } catch (err) { showError(err.message); }
        });
        hintWrap.appendChild(hBtn);
      }
    }

    const qWrap = $('brain-optimizer-questions');
    if (qWrap) {
      C.clearEl(qWrap);
      const qs = (opt && Array.isArray(opt.questions)) ? opt.questions.slice(0, 3) : [];
      qWrap.hidden = !qs.length;
      if (qs.length) {
        const qHead = C.make('strong', '', 'Clarifying questions (1 round)');
        qWrap.appendChild(qHead);
        const submitBtn = C.make('button', 'btn btn-xs btn-primary', 'Apply answers & plan');
        submitBtn.id = 'opt-submit-answers-btn';
        submitBtn.type = 'button';

        const refreshSubmitDisabled = () => {
          const count = Object.values(app.optimizerAnswers || {}).filter((v) => String(v || '').trim()).length;
          submitBtn.disabled = lockedOther || count === 0;
        };

        qs.forEach((qObj, qIdx) => {
          const qTxt = String(qObj.q || '').trim();
          const block = C.make('div', 'opt-q-block');
          block.appendChild(C.make('div', 'opt-q-text', qTxt));
          const optsRow = C.make('div', 'opt-q-opts');
          (qObj.options || []).slice(0, 4).forEach((optTxt, oIdx) => {
            const btn = C.make('button', 'chip-choice opt-q-chip', optTxt);
            btn.type = 'button';
            btn.setAttribute('data-q-index', String(qIdx));
            btn.setAttribute('data-opt-index', String(oIdx));
            const active = app.optimizerAnswers[qTxt] === optTxt;
            btn.classList.toggle('is-selected', active);
            btn.setAttribute('aria-pressed', active ? 'true' : 'false');
            btn.disabled = lockedOther;
            btn.addEventListener('click', () => {
              if (app.optimizerAnswers[qTxt] === optTxt) {
                delete app.optimizerAnswers[qTxt];
              } else {
                app.optimizerAnswers[qTxt] = optTxt;
              }
              qa('.opt-q-chip', optsRow).forEach((sib) => {
                const on = app.optimizerAnswers[qTxt] === sib.textContent;
                sib.classList.toggle('is-selected', on);
                sib.setAttribute('aria-pressed', on ? 'true' : 'false');
              });
              refreshSubmitDisabled();
            });
            optsRow.appendChild(btn);
          });
          block.appendChild(optsRow);
          qWrap.appendChild(block);
        });

        const assumpList = (opt.assumptions || []).map((a) => redactText(String(a || '').trim())).filter(Boolean);
        if (assumpList.length) {
          qWrap.appendChild(C.make('div', 'opt-assumptions-note', `Assumptions if skipped: ${assumpList.join('; ')}`));
        }

        const actRow = C.make('div', 'opt-q-actions');
        refreshSubmitDisabled();
        submitBtn.addEventListener('click', async () => {
          const payloadAns = {};
          Object.entries(app.optimizerAnswers || {}).forEach(([k, v]) => {
            if (String(v || '').trim()) payloadAns[k] = v;
          });
          try {
            await postJson('/api/optimizer/answer', { answers: payloadAns }, submitBtn);
            app.optimizerAnswers = {};
            renderAll();
          } catch (err) { showError(err.message); }
        });
        const assumpBtn = C.make('button', 'btn btn-xs', 'Proceed with assumptions');
        assumpBtn.id = 'opt-proceed-assumptions-btn';
        assumpBtn.type = 'button';
        assumpBtn.disabled = lockedOther;
        assumpBtn.title = assumpList.length ? `Assumptions: ${assumpList.join('; ')}` : 'Proceed using default assumptions';
        assumpBtn.addEventListener('click', async () => {
          try {
            await postJson('/api/optimizer/answer', { proceed_with_assumptions: true }, assumpBtn);
            app.optimizerAnswers = {};
            renderAll();
          } catch (err) { showError(err.message); }
        });
        actRow.appendChild(submitBtn);
        actRow.appendChild(assumpBtn);
        qWrap.appendChild(actRow);
      }
    }

    const chipWrap = $('brain-chips');
    if (chipWrap) {
      C.clearEl(chipWrap);
      const chips = (b.choice_chips || []).slice(0, 3);
      chipWrap.hidden = !chips.length;
      chips.forEach((choiceText) => {
        const btn = C.make('button', 'chip-choice', choiceText);
        btn.type = 'button';
        btn.addEventListener('click', () => submitBrainPrompt(choiceText, btn));
        chipWrap.appendChild(btn);
      });
    }

    const planCard = $('brain-plan-card');
    if (planCard) {
      C.clearEl(planCard);
      const plan = b.plan;
      planCard.hidden = !plan || !(plan.rows || []).length;
      if (plan && (plan.rows || []).length) {
        const isActiveRun = ['Clarifying', 'Planning', 'Running', 'Comparing'].includes(st.run_state);
        if (plan.is_fallback) {
          const fbBox = C.make('div', 'plan-fallback-warn');
          const txtCol = C.make('div', '');
          const fbReason = plan.fallback_reason || 'Brain planner unavailable; generated scoped fallback plan.';
          const omitTxt = plan.omitted_tests_reason ? ` (${plan.omitted_tests_reason})` : '';
          txtCol.appendChild(C.make('strong', '', 'Fallback plan: '));
          txtCol.appendChild(document.createTextNode(`${redactText(fbReason)}${omitTxt}`));
          fbBox.appendChild(txtCol);
          if (!isActiveRun) {
            const rpBtn = C.make('button', 'btn btn-xs btn-primary', 'Retry planning');
            rpBtn.id = 'retry-planning-btn';
            rpBtn.type = 'button';
            rpBtn.disabled = lockedOther;
            rpBtn.addEventListener('click', async () => {
              try {
                await postJson('/api/plan/retry', {}, rpBtn);
                renderAll();
                toast('Retrying Brain planner...');
              } catch (err) { showError(err.message); }
            });
            fbBox.appendChild(rpBtn);
          }
          planCard.appendChild(fbBox);
        }
        if (plan.approved) {
          const hdr = C.make('div', 'plan-summary-head');
          hdr.appendChild(C.make('strong', '', 'Approved Plan'));
          if (!isActiveRun) {
            const editBtn = C.make('button', 'btn btn-xs btn-link', 'Edit plan');
            editBtn.type = 'button';
            editBtn.addEventListener('click', async () => {
              try {
                await postJson('/api/plan/edit', {}, editBtn);
                renderAll();
              } catch (err) { showError(err.message); }
            });
            hdr.appendChild(editBtn);
          }
          planCard.appendChild(hdr);

          plan.rows.forEach((row, idx) => {
            const sRow = C.make('div', 'plan-summary-row');
            const ag = (st.agents || []).find((a) => a.id === row.agent_id);
            const agLabel = ag ? ag.name : (row.agent_id || 'Unassigned');
            const mFull = row.model || 'Auto';
            const titleSp = C.make('span', 'plan-sum-title', row.title || `Section ${idx + 1}`);
            titleSp.title = row.subtask || row.title || '';
            const agSp = C.make('span', 'pill', agLabel);
            const mSp = C.make('span', 'pill mono', C.shortModelName(mFull));
            mSp.title = mFull;
            sRow.appendChild(titleSp);
            sRow.appendChild(agSp);
            sRow.appendChild(mSp);
            planCard.appendChild(sRow);
          });
        } else {
          const hdr = C.make('div', 'pane-head-left');
          hdr.appendChild(C.make('strong', '', 'Proposed Plan'));
          planCard.appendChild(hdr);

          const editedRows = plan.rows.map((r) => Object.assign({}, r));

          // Scope overlap warning with 1-click fixes (before approving)
          if (st.comp_mode !== 'race') {
            const overlaps = computePlanOverlaps(editedRows);
            overlaps.forEach((ov) => {
              const box = C.make('div', 'overlap-warn');
              box.appendChild(C.make('strong', '', `Scope overlap: ${ov.files.join(', ')} (${ov.agent_a} & ${ov.agent_b})`));
              const act = C.make('div', 'btn-row');
              const seqBtn = C.make('button', 'btn btn-xs', `Run ${ov.agent_b} after ${ov.agent_a}`);
              seqBtn.type = 'button';
              seqBtn.addEventListener('click', async () => {
                try {
                  await postJson('/api/plan/fix-overlap', { kind: 'sequence', agent_a: ov.agent_a, agent_b: ov.agent_b }, seqBtn);
                  renderAll();
                  toast('Updated plan dependency order');
                } catch (err) { showError(err.message); }
              });
              const mergeBtn = C.make('button', 'btn btn-xs', 'Merge into one agent');
              mergeBtn.type = 'button';
              mergeBtn.addEventListener('click', async () => {
                try {
                  await postJson('/api/plan/fix-overlap', { kind: 'merge', agent_a: ov.agent_a, agent_b: ov.agent_b }, mergeBtn);
                  renderAll();
                  toast('Merged overlapping plan sections');
                } catch (err) { showError(err.message); }
              });
              act.appendChild(seqBtn);
              act.appendChild(mergeBtn);
              box.appendChild(act);
              planCard.appendChild(box);
            });
            (plan.verify_warnings || []).forEach((vw) => {
              const wBox = C.make('div', 'overlap-warn verify-dep-warn');
              wBox.appendChild(C.make('strong', '', `Verify dependency: ${vw.message || `${vw.agent_name} references ${(vw.files || []).join(', ')} (${vw.dep_name})`}`));
              if (!vw.already_dependent && vw.dep_id && vw.agent_id) {
                const act = C.make('div', 'btn-row');
                const seqBtn = C.make('button', 'btn btn-xs', `Run ${vw.agent_name || vw.agent_id} after ${vw.dep_name || vw.dep_id}`);
                seqBtn.type = 'button';
                seqBtn.addEventListener('click', async () => {
                  try {
                    await postJson('/api/plan/fix-overlap', { kind: 'sequence', agent_a: vw.dep_id, agent_b: vw.agent_id }, seqBtn);
                    renderAll();
                    toast('Updated verify dependency order');
                  } catch (err) { showError(err.message); }
                });
                act.appendChild(seqBtn);
                wBox.appendChild(act);
              }
              planCard.appendChild(wBox);
            });
          }

          editedRows.forEach((row, idx) => {
            const rowBox = C.make('div', 'plan-row');
            const top = C.make('div', 'plan-row-top');

            const titleEl = C.make('span', 'editable-box', row.title || `Section ${idx + 1}`);
            titleEl.contentEditable = 'true';
            titleEl.setAttribute('role', 'textbox');
            titleEl.setAttribute('aria-label', `Plan row ${idx + 1} title`);
            titleEl.addEventListener('input', () => { row.title = titleEl.textContent.trim(); });

            const agSel = C.make('select', 'select-ctrl select-sm');
            agSel.setAttribute('aria-label', `Plan row ${idx + 1} agent`);
            const unOpt = C.make('option', '', 'Unassigned');
            unOpt.value = '';
            agSel.appendChild(unOpt);
            (st.agents || []).forEach((a) => {
              const opt = C.make('option', '', a.name);
              opt.value = a.id;
              agSel.appendChild(opt);
            });
            agSel.value = row.agent_id || '';
            agSel.title = agSel.value || 'Unassigned';
            agSel.addEventListener('change', () => { row.agent_id = agSel.value; agSel.title = agSel.value || 'Unassigned'; });

            const rowModSel = C.make('select', 'select-ctrl select-sm');
            rowModSel.setAttribute('aria-label', `Plan row ${idx + 1} model`);
            populateModelSelect(rowModSel, row.model || 'Auto', true);
            rowModSel.addEventListener('change', () => { row.model = rowModSel.value; rowModSel.title = rowModSel.value; });

            top.appendChild(titleEl);
            top.appendChild(agSel);
            top.appendChild(rowModSel);
            rowBox.appendChild(top);

            const subEl = C.make('div', 'editable-box', row.subtask || '');
            subEl.contentEditable = 'true';
            subEl.setAttribute('role', 'textbox');
            subEl.setAttribute('aria-label', `Plan row ${idx + 1} subtask`);
            subEl.addEventListener('input', () => { row.subtask = subEl.textContent.trim(); });
            rowBox.appendChild(subEl);

            const vRow = C.make('div', 'plan-verify-row');
            vRow.appendChild(C.make('span', 'fs-meta', 'Verify:'));
            const vEl = C.make('span', 'editable-box mono plan-verify-cmd', row.verify_cmd || '');
            vEl.contentEditable = 'true';
            vEl.setAttribute('role', 'textbox');
            vEl.setAttribute('aria-label', `Plan row ${idx + 1} verify command`);
            vEl.title = row.verify_cmd || 'Optional verification command';
            vEl.addEventListener('input', () => { row.verify_cmd = vEl.textContent.trim(); });
            vRow.appendChild(vEl);
            if (row.verify_cmd && row.verify_needs_approval) {
              const vWarn = C.make('span', 'pill is-oos', 'Custom command: needs your approval');
              vWarn.title = row.verify_reason || row.verify_cmd;
              vRow.appendChild(vWarn);
              const apvBtn = C.make('button', 'btn btn-xs btn-primary', 'Approve command');
              apvBtn.type = 'button';
              apvBtn.addEventListener('click', async () => {
                try {
                  await postJson('/api/verify/approve', { command: row.verify_cmd }, apvBtn);
                  renderAll();
                  toast('Approved command for project');
                } catch (err) { showError(err.message); }
              });
              vRow.appendChild(apvBtn);
            } else if (row.verify_cmd) {
              vRow.appendChild(C.make('span', 'fs-meta', 'Allowed'));
            }
            rowBox.appendChild(vRow);
            planCard.appendChild(rowBox);
          });

          const foot = C.make('div', 'pane-head-left');
          const hasUnassigned = editedRows.some((r) => !r.agent_id);
          const hasUnapprovedVerify = editedRows.some((r) => Boolean(r.verify_cmd && r.verify_needs_approval));
          const appBtn = C.make('button', 'btn btn-sm btn-primary', 'Approve & run');
          appBtn.type = 'button';
          appBtn.disabled = hasUnassigned;
          if (hasUnassigned) appBtn.title = 'Assign all Unassigned sections before running';
          else if (hasUnapprovedVerify) appBtn.title = 'Approve custom verify command(s) first';
          appBtn.addEventListener('click', async () => {
            const doApprove = async (confirmPaid) => {
              await postJson('/api/plan/approve', { rows: editedRows, auto_approve: st.auto_approve, confirm_paid: Boolean(confirmPaid) }, appBtn);
              renderAll();
            };
            try {
              await doApprove(false);
            } catch (err) {
              if (err && err.status === 409 && err.data?.code === 'paid_provider') {
                openConfirmModal(
                  'Confirm Paid Provider Usage',
                  `${err.message || 'Paid provider confirmation required.'} Proceed with paid model calls?`,
                  'Confirm & run',
                  () => doApprove(true).catch((e2) => showError(e2.message)),
                );
                return;
              }
              showError(err.message, 'Review plan rows');
            }
          });
          foot.appendChild(appBtn);
          planCard.appendChild(foot);
        }
      }
    }

    renderContextTray();

    const sc = $('brain-scroll');
    if (sc) sc.scrollTop = sc.scrollHeight;
  }

  function renderContextTray() {
    const st = app.state;
    if (!st) return;
    const b = st.brain || {};
    const items = b.context_files || [];
    const stats = b.context_stats || { total_tokens: 0, budget_tokens: 12000, over_budget: false };
    const budgetEl = $('context-budget-label');
    const clearBtn = $('context-clear-btn');
    const chipsEl = $('context-chips');
    if (clearBtn) clearBtn.hidden = !items.length;
    if (budgetEl) {
      budgetEl.textContent = stats.over_budget
        ? `${stats.total_tokens}/${stats.budget_tokens} tok (OVER)`
        : `${stats.total_tokens || 0} tok`;
      budgetEl.classList.toggle('is-over', Boolean(stats.over_budget));
      budgetEl.title = `Context budget: ${stats.total_tokens || 0} / ${stats.budget_tokens || 12000} approx tokens`;
    }
    if (!chipsEl) return;
    C.clearEl(chipsEl);
    if (!items.length) {
      chipsEl.appendChild(C.make('span', 'context-empty', 'No context attached — + Add, drop file, or type @'));
      return;
    }
    items.forEach((item) => {
      const chip = C.make('span', 'ctx-chip');
      const disp = C.shortPath(item.name || item.path, 20);
      const txt = C.make('span', 'ctx-chip-txt mono', `${disp} (~${item.approx_tokens || 0}t)`);
      txt.title = `${item.path} (${formatBytes(item.size)})`;
      chip.title = txt.title;
      const del = C.make('button', 'chip-del', '×');
      del.type = 'button';
      del.setAttribute('aria-label', `Remove context ${item.path}`);
      del.addEventListener('click', async () => {
        try {
          await postJson('/api/context/detach', { path: item.path }, del);
          renderContextTray();
        } catch (err) { showError(err.message); }
      });
      chip.appendChild(txt);
      chip.appendChild(del);
      chipsEl.appendChild(chip);
    });
  }

  // ---------- Rendering: Agent Panes & Ghost Slots ----------
  function renderGhostSlot(container, slotNum) {
    C.clearEl(container);
    container.classList.remove('is-maximized');
    delete container.dataset.agentId;

    const head = C.make('header', 'pane-head');
    head.appendChild(C.make('h2', 'pane-title', `Slot ${slotNum} (empty)`));
    head.appendChild(C.makeStatusChip('idle', 'EMPTY'));
    container.appendChild(head);

    const ghost = C.make('div', 'ghost-card');
    ghost.appendChild(C.make('strong', '', 'Empty agent slot'));
    ghost.appendChild(C.make('span', '', 'Add an agent here without changing the 5-pane layout.'));
    const addBtn = C.make('button', 'btn btn-sm btn-primary', '+ Add agent');
    addBtn.type = 'button';
    addBtn.addEventListener('click', async () => {
      try {
        await postJson('/api/agent/add', { slot: slotNum }, addBtn);
        await loadState(false);
      } catch (err) { showError(err.message); }
    });
    ghost.appendChild(addBtn);
    container.appendChild(ghost);
  }

  function nextHealthyAltModel(curModel) {
    const st = app.state || {};
    const mCat = st.models || {};
    const fastP = mCat.presets?.fast || [];
    const reasonP = mCat.presets?.reasoning || [];
    const avail = mCat.available || [];
    const pool = [...new Set([...fastP, ...reasonP, ...avail])];
    const cooldowns = st.cooldowns || {};
    const approvedPaid = new Set((st.approved_paid_providers || []).map((p) => String(p).toLowerCase()));
    const paidProvs = new Set(['anthropic', 'openai']);
    for (const m of pool) {
      if (!m || m === 'Auto' || m === curModel) continue;
      if (cooldowns[m]) continue;
      const prov = m.includes('/') ? m.split('/')[0].toLowerCase() : '';
      if (paidProvs.has(prov) && !approvedPaid.has(prov)) continue;
      return m;
    }
    return '';
  }

  function formatAttemptSummary(agent, st) {
    const hist = Array.isArray(agent.attempt_history) ? agent.attempt_history : [];
    const maxA = Number(st?.limits?.max_attempts_per_agent || st?.retry_config?.max_attempts_per_agent || 3);
    const curA = Math.max(Number(agent.attempt || 0), hist.length, 1);
    const firstM = hist.length ? hist[0].model : (agent.model_used || agent.model || 'Auto');
    const curM = agent.retry_next_model || agent.model_used || agent.model || firstM;
    const arrow = (firstM && curM && firstM !== curM)
      ? ` · ${C.shortModelName(firstM)} -> ${C.shortModelName(curM)}`
      : (curM && curM !== 'Auto' ? ` · ${C.shortModelName(curM)}` : '');
    return `Attempt ${curA}/${maxA}${arrow}`;
  }

  function buildAttemptHistoryEl(agent, st) {
    const hist = Array.isArray(agent.attempt_history) ? agent.attempt_history : [];
    if (!hist.length && (agent.attempt || 0) <= 1) return null;
    const det = document.createElement('details');
    det.className = 'attempt-history-det';
    const sum = document.createElement('summary');
    sum.appendChild(C.makeStatusChip(agent.status === 'pass' ? 'pass' : (agent.status === 'retrying' ? 'warn' : 'idle'), formatAttemptSummary(agent, st)));
    const firstM = hist.length ? hist[0].model : '';
    const curM = agent.retry_next_model || agent.model_used || '';
    sum.title = (firstM && curM && firstM !== curM) ? `${firstM} -> ${curM}` : (curM || firstM || 'Attempt history');
    det.appendChild(sum);
    if (hist.length) {
      const list = C.make('div', 'attempt-history-list');
      hist.forEach((h) => {
        const pf = (h.partial_files || []).length ? ` · partial ${h.partial_files.length}` : '';
        const fk = h.failure_kind ? ` [${h.failure_kind}]` : '';
        const line = C.make('div', 'attempt-history-row mono', `#${h.attempt} ${C.shortModelName(h.model)} · ${h.status}${fk}${pf}`);
        line.title = redactText(`${h.model || ''}: ${h.reason || h.status}`);
        list.appendChild(line);
      });
      det.appendChild(list);
    }
    return det;
  }

  function buildFailureBarEl(agent, st) {
    const fk = String(agent.failure_kind || '');
    const isRetrying = agent.status === 'retrying';
    const isFailSt = ['fail', 'error', 'timeout', 'blocked'].includes(agent.status);
    if (!isRetrying && !isFailSt) return null;
    const bar = C.make('div', 'agent-fail-bar');
    bar.setAttribute('data-fail-kind', fk || (isRetrying ? 'rate_limit' : 'other'));
    const curModel = agent.model_used || agent.model || '';
    const altModel = nextHealthyAltModel(curModel);
    const partialCnt = Number(agent.partial_work?.count || 0);

    let msgText = '';
    if (isRetrying || fk === 'rate_limit') {
      if (isRetrying && agent.retry_wait_until) {
        const rem = Math.max(0, Math.ceil(Number(agent.retry_wait_until) - (Date.now() / 1000)));
        msgText = `Rate limit · Retrying in ${rem}s`;
      } else {
        msgText = redactText(agent.verify_error || 'Rate limit exceeded — switch model to retry');
      }
    } else if (fk === 'timeout' || fk === 'idle_timeout') {
      msgText = redactText(agent.verify_error || `Timed out after ${agent.timeout_limit || 180}s`);
    } else {
      msgText = redactText(agent.verify_error || agent.retry_feedback || 'Agent needs attention');
    }
    const msgEl = C.make('div', 'agent-fail-msg', msgText);
    if (isRetrying && agent.retry_wait_until) {
      msgEl.dataset.countdownFor = agent.id;
    }
    msgEl.title = msgText;
    bar.appendChild(msgEl);

    const acts = C.make('div', 'btn-row');
    if (isRetrying || fk === 'rate_limit') {
      const swBtn = C.make('button', 'btn btn-xs btn-primary', 'Switch model now');
      swBtn.type = 'button';
      swBtn.addEventListener('click', async () => {
        const pick = altModel || curModel;
        if (isRetrying) {
          try {
            const res = await postJson(`/api/agent/${encodeURIComponent(agent.id)}/model`, { model: pick, immediate: true }, swBtn);
            if (res.agent) Object.assign(agent, res.agent);
            toast(`Switching ${agent.name} to ${C.shortModelName(pick)} now`);
            renderAgents();
          } catch (err) { showError(err.message); }
        } else {
          retrySingleAgent(agent.id, 'Switched model after rate limit', swBtn, pick ? { model: pick } : undefined);
        }
      });
      acts.appendChild(swBtn);
    } else if (fk === 'timeout' || fk === 'idle_timeout') {
      const r10Btn = C.make('button', 'btn btn-xs btn-primary', 'Retry (10 min)');
      r10Btn.type = 'button';
      r10Btn.addEventListener('click', () => retrySingleAgent(agent.id, agent.retry_feedback || '', r10Btn, { timeout_sec: 600 }));
      acts.appendChild(r10Btn);

      if (altModel) {
        const altBtn = C.make('button', 'btn btn-xs', `Retry with ${C.shortModelName(altModel)}`);
        altBtn.type = 'button';
        altBtn.title = altModel;
        altBtn.addEventListener('click', () => retrySingleAgent(agent.id, agent.retry_feedback || '', altBtn, { model: altModel }));
        acts.appendChild(altBtn);
      }

      const spBtn = C.make('button', 'btn btn-xs', 'Split this task');
      spBtn.type = 'button';
      spBtn.title = 'Ask the Brain planner to break this subtask into smaller sections';
      spBtn.addEventListener('click', () => {
        const rawSub = String(agent.subtask || '').trim();
        submitBrainPrompt(`Split this subtask into 2 smaller, independent sections:\n${rawSub}`, spBtn);
      });
      acts.appendChild(spBtn);

      if (partialCnt > 0 && st.resume_partial !== 'never') {
        const pBtn = C.make('button', 'btn btn-xs', `Retry from partial work (${partialCnt} file${partialCnt === 1 ? '' : 's'})`);
        pBtn.type = 'button';
        pBtn.addEventListener('click', () => retrySingleAgent(agent.id, agent.retry_feedback || '', pBtn, { resume_partial: true }));
        acts.appendChild(pBtn);
      }
    } else {
      const rBtn = C.make('button', 'btn btn-xs btn-primary', 'Retry with feedback');
      rBtn.type = 'button';
      rBtn.addEventListener('click', () => retrySingleAgent(agent.id, agent.retry_feedback || '', rBtn));
      acts.appendChild(rBtn);
    }
    bar.appendChild(acts);
    return bar;
  }

  function renderAgentCard(container, agent, slotNum, extraAgentsBar) {
    if (!container) return;
    if (!agent) {
      renderGhostSlot(container, slotNum);
      if (extraAgentsBar) container.appendChild(extraAgentsBar);
      return;
    }

    C.clearEl(container);
    const st = app.state || {};
    const agentsCount = (st.agents || []).length;
    const planApproved = Boolean(st.brain && st.brain.plan && st.brain.plan.approved);
    const isRunning = agent.status === 'running' || agent.status === 'retrying';
    const isFailed = ['fail', 'error', 'timeout', 'blocked'].includes(agent.status);
    const hasSubtask = Boolean((agent.subtask || '').trim());
    const showIdleEmpty = !agent.assigned && agent.status === 'idle' && !hasSubtask && !app.addingTaskFor[agent.id];
    const isMax = app.maximizedAgentId === agent.id;
    container.classList.toggle('is-maximized', isMax);
    container.dataset.agentId = agent.id;

    // Header
    const head = C.make('header', 'pane-head');
    const left = C.make('div', 'pane-head-left');

    const nameEl = C.make('h2', 'pane-title editable-name', agent.name);
    nameEl.contentEditable = isRunning ? 'false' : 'true';
    nameEl.setAttribute('role', 'textbox');
    nameEl.setAttribute('aria-label', `Rename ${agent.name}`);
    nameEl.title = 'Click to rename agent';
    nameEl.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); nameEl.blur(); }
    });
    nameEl.addEventListener('blur', async () => {
      const nextName = nameEl.textContent.trim();
      if (!nextName) { nameEl.textContent = agent.name; return; }
      if (nextName !== agent.name) {
        try {
          const res = await postJson(`/api/agent/${encodeURIComponent(agent.id)}/rename`, { name: nextName });
          if (res.agent) agent.name = res.agent.name;
          renderBrainPane();
        } catch (err) {
          nameEl.textContent = agent.name;
          showError(err.message);
        }
      }
    });
    left.appendChild(nameEl);
    left.appendChild(C.make('span', 'role-badge', agent.role || 'Worker'));

    const modSel = C.make('select', 'select-ctrl select-sm');
    modSel.setAttribute('aria-label', `${agent.name} model`);
    populateModelSelect(modSel, agent.model || 'Auto', true);
    modSel.disabled = isRunning;
    modSel.addEventListener('change', async () => {
      try {
        await postJson(`/api/agent/${encodeURIComponent(agent.id)}/model`, { model: modSel.value }, modSel);
        agent.model = modSel.value;
        modSel.title = modSel.value;
      } catch (err) {
        showError(err.message, 'Retry selecting model');
      }
    });
    left.appendChild(modSel);

    const right = C.make('div', 'pane-head-left');
    const stKind = C.statusKind(agent.status === 'retrying' ? 'warn' : agent.status);
    right.appendChild(C.makeStatusChip(stKind, (agent.status || 'idle').toUpperCase()));
    const durVal = Number(agent.duration_sec || 0);
    const limVal = Number(agent.timeout_limit || 0);
    const elTxt = (isRunning && limVal > 0) ? `${Math.round(durVal)}s / ${limVal}s` : `${durVal.toFixed(1)}s`;
    const elEl = C.make('span', 'elapsed', elTxt);
    elEl.dataset.elapsedFor = agent.id;
    if (limVal > 0) elEl.title = `Elapsed / timeout limit (${limVal}s)`;
    right.appendChild(elEl);

    const rmBtn = C.make('button', 'icon-btn icon-btn-sm', '');
    rmBtn.type = 'button';
    rmBtn.appendChild(C.trashIcon());
    const lastRemaining = agentsCount <= 1;
    rmBtn.disabled = lastRemaining;
    rmBtn.setAttribute('aria-label', `Remove ${agent.name}`);
    rmBtn.title = lastRemaining ? 'Cannot remove the last remaining agent' : `Remove ${agent.name}`;
    rmBtn.addEventListener('click', () => handleRemoveAgent(agent, rmBtn));
    right.appendChild(rmBtn);

    head.appendChild(left);
    head.appendChild(right);
    container.appendChild(head);

    // Body
    const body = C.make('div', 'pane-body');

    // Scope chips row
    const scopeRow = C.make('div', 'agent-scope-row');
    scopeRow.appendChild(C.make('span', '', 'Scope:'));
    const scopeFiles = agent.target_files || [];
    if (!scopeFiles.length) {
      scopeRow.appendChild(C.make('span', 'fs-meta', 'all workspace'));
    } else {
      scopeFiles.slice(0, 2).forEach((f) => {
        const chip = C.make('span', 'scope-chip');
        const txt = C.make('span', 'scope-chip-txt mono', C.shortPath(f, 20));
        txt.title = f;
        chip.title = f;
        const del = C.make('button', 'chip-del', '×');
        del.type = 'button';
        del.disabled = isRunning;
        del.setAttribute('aria-label', `Remove scope ${f} from ${agent.name}`);
        del.addEventListener('click', async () => {
          const next = scopeFiles.filter((x) => x !== f);
          try {
            const res = await postJson(`/api/agent/${encodeURIComponent(agent.id)}/scope`, { target_files: next }, del);
            if (res.agent) Object.assign(agent, res.agent);
            renderAgents();
          } catch (err) { showError(err.message); }
        });
        chip.appendChild(txt);
        chip.appendChild(del);
        scopeRow.appendChild(chip);
      });
      if (scopeFiles.length > 2) {
        const moreChip = C.make('span', 'scope-chip mono', `+${scopeFiles.length - 2}`);
        moreChip.title = scopeFiles.slice(2).join(', ');
        scopeRow.appendChild(moreChip);
      }
    }
    const scopeAdd = C.make('button', 'btn btn-xs', '+ Scope');
    scopeAdd.type = 'button';
    scopeAdd.disabled = isRunning;
    scopeAdd.addEventListener('click', () => {
      openFsPicker({
        title: `Allowed scope for ${agent.name}`,
        initial: scopeFiles,
        confirmLabel: 'Save scope',
        onConfirm: async (paths, btn) => {
          try {
            const res = await postJson(`/api/agent/${encodeURIComponent(agent.id)}/scope`, { target_files: paths }, btn);
            if (res.agent) Object.assign(agent, res.agent);
            renderAgents();
          } catch (err) { showError(err.message); }
        },
      });
    });
    scopeRow.appendChild(scopeAdd);
    body.appendChild(scopeRow);

    if (showIdleEmpty) {
      const empty = C.make('div', 'agent-empty');
      empty.appendChild(C.make('strong', '', 'Waiting for a plan'));
      empty.appendChild(C.make('span', '', 'Send a goal in the Brain pane or click Add task below.'));
      body.appendChild(empty);
    } else {
      const attEl = buildAttemptHistoryEl(agent, st);
      if (attEl) body.appendChild(attEl);

      const failBarEl = buildFailureBarEl(agent, st);
      if (failBarEl) body.appendChild(failBarEl);

      const subWrap = C.make('div', 'subtask-wrap');
      const expanded = Boolean(app.expandedSubtasks[agent.id]);
      const subText = agent.subtask || '';
      const subBox = C.make('div', 'editable-box agent-subtask');
      const subInner = C.make('div', 'agent-subtask-inner' + (expanded ? '' : ' is-clamped'), subText);
      subInner.dataset.subtaskFor = agent.id;
      subInner.contentEditable = isRunning ? 'false' : 'true';
      subInner.setAttribute('role', 'textbox');
      subInner.setAttribute('aria-label', `${agent.name} subtask`);
      subInner.addEventListener('blur', async () => {
        const nextTxt = subInner.textContent.trim();
        if (!isRunning && nextTxt !== subText.trim()) {
          try {
            await postJson(`/api/agent/${encodeURIComponent(agent.id)}/subtask`, { subtask: nextTxt });
            agent.subtask = nextTxt;
            if (!nextTxt) delete app.addingTaskFor[agent.id];
          } catch (err) {
            showError(err.message, 'Edit skipped');
          }
        }
      });
      subBox.appendChild(subInner);
      subWrap.appendChild(subBox);
      const lineCount = subText.split(/\r?\n/).length;
      if (lineCount > 3 || subText.length > 125) {
        const toggleBtn = C.make('button', 'btn btn-xs btn-link subtask-toggle', expanded ? 'Show less' : 'Show more');
        toggleBtn.type = 'button';
        toggleBtn.addEventListener('click', () => {
          app.expandedSubtasks[agent.id] = !app.expandedSubtasks[agent.id];
          renderAgents();
        });
        subWrap.appendChild(toggleBtn);
      }
      body.appendChild(subWrap);

      const logWrap = C.make('div', 'log-wrap');
      const bar = C.make('div', 'log-toolbar');
      const lineTotal = agent.log_count || (agent.logs || []).length;
      const metaLeft = C.make('div', 'pane-head-left');
      const metaSpan = C.make('span', '', `Log (${Math.min(2000, (agent.logs || []).length)}/${lineTotal} lines)`);
      metaSpan.dataset.logMetaFor = agent.id;
      metaLeft.appendChild(metaSpan);
      if (isRunning) {
        const lastSec = agent.last_activity_ts ? Math.max(0, Math.round((Date.now() / 1000) - Number(agent.last_activity_ts))) : 0;
        const lastOut = C.make('span', 'fs-meta', `· last output ${lastSec}s ago`);
        lastOut.dataset.lastOutFor = agent.id;
        metaLeft.appendChild(lastOut);
      }

      const actionsWrap = C.make('div', 'log-toolbar-actions');
      const jumpBtn = C.make('button', 'btn btn-sm btn-primary', 'Jump to latest');
      jumpBtn.type = 'button';
      jumpBtn.hidden = !app.userPausedScroll[agent.id];

      const dl = C.make('a', '', 'Download full log');
      dl.href = `/api/agent/${encodeURIComponent(agent.id)}/log`;
      dl.download = `${agent.id}.log`;

      actionsWrap.appendChild(jumpBtn);
      actionsWrap.appendChild(dl);
      bar.appendChild(metaLeft);
      bar.appendChild(actionsWrap);
      logWrap.appendChild(bar);

      const pre = C.make('pre', 'agent-log');
      pre.textContent = (agent.logs || []).join('\n') || (isRunning ? 'Waiting for OpenCode output...' : 'No log output yet.');
      pre.dataset.logFor = agent.id;

      jumpBtn.addEventListener('click', () => {
        app.userPausedScroll[agent.id] = false;
        pre.scrollTop = pre.scrollHeight;
        jumpBtn.hidden = true;
      });
      pre.addEventListener('scroll', () => {
        const atBottom = (pre.scrollHeight - pre.scrollTop - pre.clientHeight) < 28;
        app.userPausedScroll[agent.id] = !atBottom;
        jumpBtn.hidden = atBottom;
      });

      logWrap.appendChild(pre);
      body.appendChild(logWrap);

      if (!app.userPausedScroll[agent.id]) {
        window.requestAnimationFrame(() => { pre.scrollTop = pre.scrollHeight; });
      }

      const filesRow = C.make('div', 'agent-files');
      const vCode = agent.verify_exit_code;
      const skippedFail = (vCode === null || vCode === undefined || vCode === -1) && (isFailed || agent.status === 'retrying' || agent.status === 'stopped');
      const vText = vCode === 0
        ? 'Verify: pass'
        : (skippedFail ? 'Verify: skipped (agent failed)' : (vCode !== null && vCode !== undefined ? `Verify: fail (${vCode})` : 'Verify: not run'));
      const vKind = vCode === 0 ? 'pass' : (skippedFail ? 'warn' : (vCode !== null && vCode !== undefined ? 'fail' : 'idle'));
      filesRow.appendChild(C.makeStatusChip(vKind, vText));

      const oosSet = new Set(agent.out_of_scope_files || []);
      const chFiles = agent.files_changed || [];
      chFiles.slice(0, 2).forEach((f) => {
        const dispF = C.shortPath(f, 20);
        const p = C.make('span', 'pill' + (oosSet.has(f) ? ' is-oos' : ''), oosSet.has(f) ? `${dispF} (oos)` : dispF);
        p.title = f;
        filesRow.appendChild(p);
      });
      if (chFiles.length > 2) {
        const moreF = C.make('span', 'pill', `+${chFiles.length - 2}`);
        moreF.title = chFiles.slice(2).join(', ');
        filesRow.appendChild(moreF);
      }
      body.appendChild(filesRow);
    }
    container.appendChild(body);

    if (extraAgentsBar) {
      container.appendChild(extraAgentsBar);
    }

    // Footer
    const foot = C.make('footer', 'pane-foot');
    const btns = C.make('div', 'btn-row');
    if (showIdleEmpty) {
      const addTaskBtn = C.make('button', 'btn btn-sm btn-primary add-task-btn', 'Add task');
      addTaskBtn.type = 'button';
      addTaskBtn.addEventListener('click', () => {
        app.addingTaskFor[agent.id] = true;
        renderAgents();
        document.querySelector(`[data-subtask-for="${agent.id}"]`)?.focus();
      });
      btns.appendChild(addTaskBtn);
    } else {
      const runBtn = C.make('button', 'btn btn-sm', 'Run');
      runBtn.type = 'button';
      runBtn.disabled = isRunning || !planApproved || !(agent.subtask || '').trim();
      runBtn.addEventListener('click', () => retrySingleAgent(agent.id, '', runBtn));

      const stopBtn = C.make('button', 'btn btn-sm btn-danger', 'Stop');
      stopBtn.type = 'button';
      stopBtn.disabled = !isRunning;
      stopBtn.addEventListener('click', () => postJson('/api/stop', { agent_id: agent.id }, stopBtn).catch((e) => showError(e.message, 'Try Stop all')));

      btns.appendChild(runBtn);
      btns.appendChild(stopBtn);

      if (isFailed) {
        const retryBtn = C.make('button', 'btn btn-sm', 'Retry');
        retryBtn.type = 'button';
        retryBtn.title = agent.retry_feedback ? `Prefilled: ${agent.retry_feedback}` : 'Retry this agent only';
        retryBtn.addEventListener('click', () => retrySingleAgent(agent.id, agent.retry_feedback || '', retryBtn));
        btns.appendChild(retryBtn);
      }

      const toSel = C.make('select', 'select-ctrl select-xs');
      toSel.setAttribute('aria-label', `${agent.name} timeout override`);
      toSel.title = 'Per-agent timeout override';
      [['default', 'Timeout: Def'], ['180', '3m'], ['360', '6m'], ['600', '10m'], ['900', '15m']].forEach(([val, lbl]) => {
        const opt = C.make('option', '', lbl);
        opt.value = val;
        toSel.appendChild(opt);
      });
      const curOvr = agent.timeout_override ? String(agent.timeout_override) : 'default';
      if (!['default', '180', '360', '600', '900'].includes(curOvr)) {
        const cust = C.make('option', '', `${Math.round(Number(curOvr) / 60)}m`);
        cust.value = curOvr;
        toSel.appendChild(cust);
      }
      toSel.value = curOvr;
      toSel.disabled = isRunning;
      toSel.addEventListener('change', async () => {
        try {
          const res = await postJson(`/api/agent/${encodeURIComponent(agent.id)}/timeout`, { timeout_sec: toSel.value }, toSel);
          if (res.agent) Object.assign(agent, res.agent);
        } catch (err) { showError(err.message); }
      });
      btns.appendChild(toSel);
    }

    const maxBtn = C.make('button', 'btn btn-sm', isMax ? 'Restore' : 'Maximize');
    maxBtn.type = 'button';
    maxBtn.addEventListener('click', () => {
      app.maximizedAgentId = isMax ? null : agent.id;
      renderAgents();
    });

    foot.appendChild(btns);
    foot.appendChild(maxBtn);
    container.appendChild(foot);
  }

  async function handleRemoveAgent(agent, btn) {
    const execRemove = async () => {
      try {
        await deleteJson(`/api/agents/${encodeURIComponent(agent.id)}`, btn);
        if (app.maximizedAgentId === agent.id) app.maximizedAgentId = null;
        if (app.swappedIntoA3 === agent.id) app.swappedIntoA3 = null;
        renderAll();
        toast(`Removed ${agent.name}`, {
          duration: 8000,
          onUndo: async () => {
            await postJson(`/api/agents/${encodeURIComponent(agent.id)}/restore`, {});
            renderAll();
            toast(`Restored ${agent.name}`);
          },
        });
      } catch (err) {
        showError(err.message, 'Retry removing agent');
      }
    };

    if (agent.status === 'running') {
      openConfirmModal(
        `Stop and remove ${agent.name}?`,
        `${agent.name} is currently running. Removing it kills its process tree, cleans up its sandbox, and marks its plan section Unassigned.`,
        'Stop & remove',
        execRemove,
      );
      return;
    }
    await execRemove();
  }

  function renderAgents() {
    const st = app.state;
    if (!st) return;
    const grid = $('workspace-grid');
    if (grid) grid.classList.toggle('has-maximized', Boolean(app.maximizedAgentId));

    const list = st.agents || [];
    const bySlot = (s) => list.find((a) => Number(a.slot || a.index) === s) || null;
    const a1 = bySlot(1);
    const a2 = bySlot(2);
    const baseA3 = bySlot(3);
    const swapped = app.swappedIntoA3 ? list.find((a) => a.id === app.swappedIntoA3) : null;
    const a3 = swapped || baseA3;

    let extraBar = null;
    const shownIds = new Set([a1?.id, a2?.id, a3?.id].filter(Boolean));
    const extras = list.filter((a) => !shownIds.has(a.id));
    if (extras.length) {
      extraBar = C.make('div', 'more-agents-strip');
      extraBar.setAttribute('aria-label', 'More agents');
      extraBar.appendChild(C.make('span', '', 'More agents:'));
      extras.forEach((ag) => {
        const btn = C.make('button', 'btn btn-xs', `${ag.name} (${ag.status})`);
        btn.type = 'button';
        btn.addEventListener('click', () => {
          app.swappedIntoA3 = (baseA3 && ag.id === baseA3.id) ? null : ag.id;
          renderAgents();
        });
        extraBar.appendChild(btn);
      });
    }

    renderAgentCard($('slot-a1'), a1, 1, null);
    renderAgentCard($('slot-a2'), a2, 2, null);
    renderAgentCard($('slot-a3'), a3, 3, extraBar);
  }

  // ---------- Rendering: Output Pane ----------
  function setOutputTab(tabName) {
    app.outputTab = ['final', 'verdict', 'diff', 'verify'].includes(tabName) ? tabName : 'final';
    qa('.tab-btn[data-out-tab]').forEach((btn) => {
      const on = btn.getAttribute('data-out-tab') === app.outputTab;
      btn.classList.toggle('is-active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    ['final', 'verdict', 'diff', 'verify'].forEach((k) => {
      const p = $(`out-panel-${k}`);
      if (p) p.hidden = k !== app.outputTab;
    });
  }

  function renderOutput() {
    const st = app.state;
    if (!st) return;
    const out = st.output || {};
    const comp = st.comp_result || null;

    const sumBadge = $('comp-summary-badge');
    const sumTxt = $('comp-summary-text');
    if (sumBadge && sumTxt) {
      const kind = !comp ? 'idle' : C.statusKind(comp.overall);
      sumBadge.setAttribute('data-kind', kind);
      const oldIcon = sumBadge.querySelector('svg');
      if (oldIcon) oldIcon.replaceWith(C.statusIcon(kind));
      const ovLabel = !comp ? '' : (comp.overall === 'NEEDS ATTENTION' ? 'Needs attention' : comp.overall);
      sumTxt.textContent = !comp ? 'Waiting' : `${comp.mode.toUpperCase()} · ${ovLabel}`;
    }

    const errBanner = $('output-error-banner');
    if (errBanner) {
      const be = st.banner_error;
      // Split/Race Verdict has one unified Needs attention (N) panel; show top banner only before comparison result exists
      errBanner.hidden = !be || Boolean(comp);
      if (be && !comp) {
        $('output-error-title').textContent = `${be.agent_name || 'Agent'} needs attention`;
        $('output-error-detail').textContent = be.reason || '';
        $('banner-retry-btn').onclick = () => retrySingleAgent(be.agent_id, be.reason || '', $('banner-retry-btn'));
      }
    }

    const pFinal = $('out-panel-final');
    if (pFinal) {
      C.clearEl(pFinal);
      const items = comp ? (comp.mode === 'race' ? (comp.candidates || []) : (comp.rows || [])) : [];
      if (comp && items.length) {
        const failedItems = items.filter((r) => !r.verify_passed && r.failure_kind !== 'blocked_by_dependency');
        const unresolvedC = (comp.conflicts || []).filter((c) => !c.resolution);
        const tFiles = comp.tampered_files || [];
        const hasTamper = Boolean(comp.tamper_detected || tFiles.length);
        const hasIssues = hasTamper || failedItems.length > 0 || unresolvedC.length > 0 || comp.overall !== 'PASS' || st.run_state === 'Error' || st.run_state === 'Needs attention';
        const oCard = C.make('section', 'final-outcome-card' + (hasIssues ? ' has-issues' : ''));
        oCard.setAttribute('aria-label', 'Run outcome summary');
        const oHead = C.make('div', 'final-outcome-head');
        const kindLabels = [...new Set(failedItems.map((r) => {
          const fk = String(r.failure_kind || '').replace(/_/g, ' ');
          return fk || 'error';
        }))];
        const stagedCnt = (out.apply_files || comp.staged_files || []).length;
        const headline = hasTamper
          ? `Needs attention: worker modified the real workspace (${tFiles.join(', ')})`
          : (failedItems.length
            ? `${failedItems.length} of ${items.length} agent${items.length === 1 ? '' : 's'} failed${kindLabels.length ? `: ${kindLabels.join(', ')}` : ''}. ${stagedCnt ? 'Review issues before applying.' : 'Nothing to apply.'}`
            : (unresolvedC.length
              ? `${unresolvedC.length} unresolved merge conflict(s). Nothing ready to apply.`
              : `All ${items.length} agent${items.length === 1 ? '' : 's'} passed. ${stagedCnt ? `${stagedCnt} file(s) ready to apply.` : (comp.summary || 'Complete.')}`));
        oHead.appendChild(C.makeStatusChip(hasIssues ? 'warn' : 'pass', hasIssues ? 'Finished with issues' : 'PASS'));
        oHead.appendChild(C.make('strong', '', headline));
        oCard.appendChild(oHead);

        const oRows = C.make('div', 'final-outcome-rows');
        items.forEach((r) => {
          const ag = (st.agents || []).find((a) => a.id === r.agent_id) || {};
          const rowEl = C.make('div', 'final-outcome-row');
          const fk = String(r.failure_kind || ag.failure_kind || '');
          const mod = C.shortModelName(r.model_used || ag.model_used || 'Auto');
          const statusLbl = r.verify_status_label || (r.verify_passed ? 'PASS' : (fk ? fk.replace(/_/g, ' ') : (r.status || 'fail')));
          const info = C.make('span', 'final-outcome-info', `${r.name} (${mod}) · ${statusLbl} · +${r.lines_added || 0}/-${r.lines_deleted || 0}`);
          info.title = r.retry_feedback || `${r.name}: ${statusLbl}`;
          rowEl.appendChild(info);

          const acts = C.make('div', 'btn-row');
          if (!r.verify_passed && fk !== 'blocked_by_dependency') {
            const pCnt = Number((r.partial_files || []).length || ag.partial_work?.count || 0);
            if (pCnt > 0 && st.resume_partial !== 'never') {
              const pBtn = C.make('button', 'btn btn-xs', `Retry partial (${pCnt})`);
              pBtn.type = 'button';
              pBtn.addEventListener('click', () => retrySingleAgent(r.agent_id, r.retry_feedback || '', pBtn, { resume_partial: true }));
              acts.appendChild(pBtn);
            }
            const rBtn = C.make('button', 'btn btn-xs btn-primary', fk === 'timeout' ? 'Retry (10m)' : 'Retry');
            rBtn.type = 'button';
            rBtn.addEventListener('click', () => retrySingleAgent(r.agent_id, r.retry_feedback || '', rBtn, fk === 'timeout' ? { timeout_sec: 600 } : undefined));
            acts.appendChild(rBtn);
          } else {
            const vBtn = C.make('button', 'btn btn-xs', 'Verdict');
            vBtn.type = 'button';
            vBtn.addEventListener('click', () => setOutputTab('verdict'));
            acts.appendChild(vBtn);
          }
          rowEl.appendChild(acts);
          oRows.appendChild(rowEl);
        });
        oCard.appendChild(oRows);
        pFinal.appendChild(oCard);

        const detNarrative = document.createElement('details');
        detNarrative.className = 'final-brain-details';
        detNarrative.appendChild(C.make('summary', '', 'Full Brain review reply'));
        const mdBody = C.make('div', '');
        C.renderMarkdown(mdBody, redactText(out.final_text || 'No output yet.'));
        detNarrative.appendChild(mdBody);
        pFinal.appendChild(detNarrative);
      } else if (out.final_text) {
        C.renderMarkdown(pFinal, redactText(out.final_text));
      } else {
        pFinal.appendChild(C.make('pre', 'pre-block', 'No output yet.'));
      }
    }

    C.renderVerdict($('out-panel-verdict'), comp, {
      activePrompt: st.brain?.active_prompt || '',
      onOpenVerify: () => setOutputTab('verify'),
      onRetryAgent: (aid, fb, btn, opts) => retrySingleAgent(aid, fb, btn, opts),
      onSelectWinner: async (aid, btn) => {
        try {
          await postJson('/api/comp/mode', { mode: 'race', select_winner: aid }, btn);
          renderAll();
          toast('Selected Race winner and sent to Brain; click Apply to workspace when ready.');
        } catch (err) {
          showError(err.message, 'Retry selecting candidate');
        }
      },
      onResolveConflict: async (path, choice, btn) => {
        try {
          await postJson('/api/comp/resolve', { path, choice }, btn);
          renderAll();
          toast(`Resolved ${path} (${choice})`);
        } catch (err) {
          showError(err.message, 'Retry resolving conflict');
        }
      },
    });

    C.renderDiff($('out-panel-diff'), out.diff || '');

    const pVerify = $('out-panel-verify');
    if (pVerify) {
      C.clearEl(pVerify);
      pVerify.appendChild(C.make('pre', 'pre-block', out.verify_log || 'No verification logs yet.'));
    }

    const applyBtn = $('out-apply-btn');
    if (applyBtn) {
      const hasConflicts = Boolean(comp && (comp.conflicts || []).some((c) => !c.resolution));
      const ready = Boolean(comp && !hasConflicts && ['Done', 'Error', 'Needs attention', 'Reviewing', 'Comparing'].includes(st.run_state) && (out.apply_files || []).length);
      const isUnverified = Boolean(out.staged_unverified || comp?.staged_unverified || (comp && comp.overall !== 'PASS'));
      applyBtn.hidden = !ready;
      applyBtn.disabled = !ready;
      applyBtn.textContent = out.applied ? 'Applied' : (isUnverified ? 'Apply (unverified)' : 'Apply to workspace');
    }
    setOutputTab(app.outputTab);
  }

  function renderAll() {
    renderTopbar();
    renderBrainPane();
    renderAgents();
    renderOutput();
  }

  // ---------- Actions & @ Autocomplete ----------
  async function submitBrainPrompt(explicitPrompt, triggerBtn) {
    const input = $('brain-input');
    const text = (explicitPrompt !== undefined ? explicitPrompt : (input ? input.value : '')).trim();
    if (!text || app.busy) return;
    hideAtMenu();
    app.busy = true;
    app.optimizerExpanded = false;
    app.optimizerEditing = false;
    const btn = triggerBtn || $('brain-send-btn');
    if (app.state && app.state.brain) {
      app.state.brain.original_prompt = text;
    }
    try {
      await postJson('/api/task', { prompt: text, auto_approve: app.state?.auto_approve }, btn);
      if (explicitPrompt === undefined && input) input.value = '';
      renderAll();
    } catch (err) {
      showError(err.message, 'Edit prompt and resend');
    } finally {
      app.busy = false;
    }
  }

  async function retrySingleAgent(agentId, feedback, triggerBtn, extraOpts) {
    if (!agentId) return;
    const payload = Object.assign({ feedback: feedback || '' }, extraOpts || {});
    const execRetry = async () => {
      await postJson(`/api/agent/${encodeURIComponent(agentId)}/retry`, payload, triggerBtn);
      renderAll();
      toast(`Retrying ${agentId}...`);
    };
    try {
      await execRetry();
    } catch (err) {
      if (err && err.status === 409 && err.data?.code === 'paid_provider') {
        const prov = (err.data.providers || [])[0] || '';
        openConfirmModal(
          'Confirm Paid Provider Usage',
          `${err.message || 'Paid provider confirmation required.'} Proceed with paid model calls?`,
          'Confirm & retry',
          async () => {
            if (prov) await postJson('/api/brain/config', { approve_paid_provider: prov });
            await execRetry();
          },
        );
        return;
      }
      showError(err.message, 'Check agent subtask');
    }
  }

  function hideAtMenu() {
    const menu = $('at-autocomplete');
    if (menu) { menu.hidden = true; C.clearEl(menu); }
    app.atMatches = [];
    app.atTokenStart = -1;
  }

  function renderAtMenu() {
    const menu = $('at-autocomplete');
    if (!menu) return;
    C.clearEl(menu);
    if (!app.atMatches.length) { menu.hidden = true; return; }
    app.atMatches.forEach((item, idx) => {
      const b = C.make('button', 'at-item' + (idx === app.atIndex ? ' is-active' : ''), item.path);
      b.type = 'button';
      b.setAttribute('role', 'option');
      b.addEventListener('mousedown', (e) => {
        e.preventDefault();
        pickAtMatch(item.path);
      });
      menu.appendChild(b);
    });
    menu.hidden = false;
  }

  async function pickAtMatch(relPath) {
    const input = $('brain-input');
    if (!input || app.atTokenStart < 0) return;
    const pos = input.selectionStart || 0;
    const before = input.value.slice(0, app.atTokenStart);
    const after = input.value.slice(pos);
    input.value = `${before}@${relPath} ${after}`;
    hideAtMenu();
    input.focus();
    try {
      await postJson('/api/context/attach', { paths: [relPath] });
      renderContextTray();
    } catch (err) {
      showError(err.message);
    }
  }

  async function handleAtTyping() {
    const input = $('brain-input');
    if (!input) return;
    const pos = input.selectionStart || 0;
    const slice = input.value.slice(0, pos);
    const m = slice.match(/(?:^|\s)@([^\s@]*)$/);
    if (!m) { hideAtMenu(); return; }
    app.atTokenStart = pos - m[1].length - 1;
    const q = m[1];
    try {
      const data = await getJson(`/api/fs/tree?q=${encodeURIComponent(q)}`);
      app.atMatches = (data.items || []).filter((x) => !x.excluded && !x.binary).slice(0, 8);
      app.atIndex = 0;
      renderAtMenu();
    } catch (_) {
      hideAtMenu();
    }
  }

  async function openApplyModal() {
    const list = $('apply-file-list');
    const warnBox = $('apply-warnings');
    C.clearEl(list);
    if (warnBox) C.clearEl(warnBox);
    app.applyPreview = { verify_failed: false, modified_files: [] };
    try {
      const prev = await getJson('/api/output/apply-preview');
      app.applyPreview = prev || app.applyPreview;
    } catch (_) {}

    const prev = app.applyPreview || {};
    if (warnBox && prev.verify_failed) {
      const lbl = document.createElement('label');
      lbl.className = 'apply-force-row';
      const cb = document.createElement('input');
      cb.type = 'checkbox';
      cb.id = 'apply-force-failed-cb';
      lbl.appendChild(cb);
      lbl.appendChild(document.createTextNode(' Apply anyway (verification failed)'));
      warnBox.appendChild(lbl);
    }

    const dirtyMap = {};
    (prev.modified_files || []).forEach((m) => { dirtyMap[m.path] = m; });
    const files = prev.apply_files || (app.state && app.state.output && app.state.output.apply_files) || [];
    files.forEach((f) => {
      const li = C.make('li', '');
      li.appendChild(C.make('span', 'mono', f));
      if (dirtyMap[f]) {
        const lbl = document.createElement('label');
        lbl.className = 'apply-overwrite-lbl';
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.className = 'apply-overwrite-cb';
        cb.value = f;
        lbl.appendChild(cb);
        lbl.appendChild(document.createTextNode(' Overwrite (modified in workspace)'));
        li.appendChild(lbl);
      }
      list.appendChild(li);
    });
    $('apply-modal').hidden = false;
    $('apply-confirm-btn').focus();
  }

  function closeApplyModal() {
    $('apply-modal').hidden = true;
    if ($('apply-warnings')) C.clearEl($('apply-warnings'));
    if ($('apply-file-list')) C.clearEl($('apply-file-list'));
  }

  function toggleBrainDrawer(force) {
    const pane = $('pane-brain');
    const bd = $('brain-backdrop');
    const btn = $('brain-drawer-btn');
    app.drawerOpen = typeof force === 'boolean' ? force : !app.drawerOpen;
    if (pane) pane.classList.toggle('is-drawer-open', app.drawerOpen);
    if (bd) bd.hidden = !app.drawerOpen;
    if (btn) btn.setAttribute('aria-expanded', app.drawerOpen ? 'true' : 'false');
    if (app.drawerOpen) {
      app.unreadBrainCount = 0;
      renderTopbar();
      $('brain-input')?.focus();
    }
  }

  function setMobileView(view) {
    const grid = $('workspace-grid');
    if (grid) grid.setAttribute('data-mobile-view', view);
    qa('[data-mobile-tab]').forEach((b) => {
      const on = b.getAttribute('data-mobile-tab') === view;
      b.classList.toggle('is-active', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }

  // ---------- SSE Live Stream ----------
  async function loadState(refreshLink) {
    const params = [];
    if (IS_DEMO) {
      params.push(`demo=${encodeURIComponent(DEMO_PARAM)}`);
      if (DEMO_MODE_PARAM) params.push(`mode=${encodeURIComponent(DEMO_MODE_PARAM)}`);
    }
    if (refreshLink) params.push('refresh=1');
    const qs = params.length ? `?${params.join('&')}` : '';
    await getJson(`/api/state${qs}`, { allowReset: IS_DEMO || !app.state });
    if (app.state.output && app.state.output.active_tab) {
      app.outputTab = app.state.output.active_tab;
    }
    renderAll();
    if (IS_DEMO && app.state.demo_undo) {
      toast(`Removed ${app.state.demo_undo.agent_name}`, { duration: 60000, onUndo: async () => toast('Restored agent') });
    }
    const hydroTag = IS_DEMO
      ? (DEMO_PARAM === 'reliability'
        ? 'demo-reliability'
        : (DEMO_PARAM === 'optimizer_questions'
          ? 'demo-optimizer-questions'
          : (DEMO_PARAM === 'optimizer'
            ? 'demo-optimizer'
            : (DEMO_PARAM === 'final_race' || (DEMO_PARAM === 'final' && DEMO_MODE_PARAM === 'race')
              ? 'demo-final-race'
              : (DEMO_PARAM === 'final' || DEMO_PARAM === 'final_split'
                ? 'demo-final'
                : (DEMO_PARAM === 'race' ? 'demo-race' : 'demo'))))))
      : 'live';
    document.body.dataset.hydrated = hydroTag;
  }

  function connectSSE() {
    if (IS_DEMO) return;
    if (app.es) app.es.close();
    const chip = $('sse-chip');
    const es = new EventSource('/api/events');
    app.es = es;

    es.onopen = () => {
      app.reconnectDelay = 1000;
      if (chip) chip.hidden = true;
      loadState(false).catch(() => {});
    };

    es.onerror = () => {
      es.close();
      if (chip) chip.hidden = false;
      window.clearTimeout(app.reconnectTimer);
      app.reconnectTimer = window.setTimeout(() => {
        app.reconnectDelay = Math.min(10000, app.reconnectDelay * 2);
        connectSSE();
      }, app.reconnectDelay);
    };

    es.addEventListener('run.state', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || isStaleSse(d)) return;
      noteSseSeq(d);
      app.state.run_state = d.run_state || app.state.run_state;
      if (d.run_started_at !== undefined) app.state.run_started_at = d.run_started_at;
      if (d.limits) app.state.limits = d.limits;
      if (d.controller_tab_id !== undefined) app.state.controller_tab_id = d.controller_tab_id;
      app.state.attention_pane = d.attention_pane !== undefined ? d.attention_pane : app.state.attention_pane;
      if (d.brain_stage) app.state.brain.stage = d.brain_stage;
      if (d.review_status !== undefined) app.state.brain.review_status = d.review_status;
      if (d.review_error !== undefined) app.state.brain.review_error = d.review_error;
      if (d.banner_error !== undefined) app.state.banner_error = d.banner_error;
      if (d.brain_link) app.state.brain.link = d.brain_link;
      if (d.is_git_repo !== undefined) app.state.is_git_repo = d.is_git_repo;
      if (d.callback_errors !== undefined) app.state.callback_errors = d.callback_errors;
      if (d.degraded !== undefined) app.state.degraded = d.degraded;
      if (d.degraded_count !== undefined) app.state.degraded_count = d.degraded_count;
      if (app.state.run_state === 'Comparing') app.outputTab = 'verdict';
      renderTopbar();
      renderBrainPane();
      renderOutput();
    });

    es.addEventListener('resync', (ev) => {
      let d = {};
      try {
        d = JSON.parse(ev.data || '{}');
      } catch (_) {}
      const sameRun = !d.run_id || (app.state && app.state.run_id === d.run_id);
      const srvSeq = Number(d.state_seq || 0);
      const curSeq = Number(app.state?.state_seq || 0);
      if (sameRun && srvSeq > 0 && curSeq >= srvSeq) {
        return;
      }
      loadState(false).catch(() => {});
    });

    es.addEventListener('brain.message', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || !d.message) return;
      noteSseSeq(d);
      const msgs = app.state.brain.messages || [];
      if (!msgs.some((m) => m.id === d.message.id)) msgs.push(d.message);
      if (d.link) app.state.brain.link = d.link;
      if (window.innerWidth < 1100 && !app.drawerOpen) app.unreadBrainCount += 1;
      renderTopbar();
      renderBrainPane();
    });

    es.addEventListener('optimizer.started', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || !app.state.brain) return;
      noteSseSeq(d);
      if (d.run_id) app.state.run_id = d.run_id;
      if (d.original_prompt) app.state.brain.original_prompt = d.original_prompt;
      app.state.brain.review_status = 'Optimizing...';
      app.state.brain.optimizer = Object.assign(app.state.brain.optimizer || {}, {
        status: 'running',
        model: d.model || '',
        mode: d.mode || 'auto',
        engine: d.model ? `Optimizer (model ${d.model})` : 'Optimizer',
        original_tokens: d.original_tokens || 0,
      });
      renderBrainPane();
    });

    es.addEventListener('optimizer.done', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || !app.state.brain || !d.optimizer) return;
      noteSseSeq(d);
      if (d.run_id) app.state.run_id = d.run_id;
      if (d.original_prompt) app.state.brain.original_prompt = d.original_prompt;
      if (d.active_prompt) app.state.brain.active_prompt = d.active_prompt;
      app.state.brain.optimizer = d.optimizer;
      app.optimizerEditing = false;
      renderBrainPane();
    });

    const handlePlanEvent = (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state) return;
      noteSseSeq(d);
      app.state.brain.plan = d.plan || null;
      if (d.choice_chips !== undefined) app.state.brain.choice_chips = d.choice_chips || [];
      if (window.innerWidth < 1100 && !app.drawerOpen) app.unreadBrainCount += 1;
      renderTopbar();
      renderBrainPane();
    };
    es.addEventListener('plan.proposed', handlePlanEvent);
    es.addEventListener('plan.updated', handlePlanEvent);

    es.addEventListener('context.updated', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state) return;
      app.state.brain.context_files = d.context_files || [];
      app.state.brain.context_stats = d.context_stats || app.state.brain.context_stats;
      renderContextTray();
    });

    es.addEventListener('agent.update', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || !d.agent) return;
      noteSseSeq(d);
      const idx = (app.state.agents || []).findIndex((a) => a.id === d.agent.id);
      if (idx >= 0) app.state.agents[idx] = d.agent;
      else app.state.agents.push(d.agent);
      renderAgents();
      renderTopbar();
    });

    es.addEventListener('agent.removed', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || !d.agent_id) return;
      app.state.agents = (app.state.agents || []).filter((a) => a.id !== d.agent_id);
      renderAgents();
      renderTopbar();
      renderBrainPane();
    });

    es.addEventListener('agent.retry', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      const aid = d.agent || d.agent_id;
      if (!app.state || !aid) return;
      const ag = (app.state.agents || []).find((a) => a.id === aid);
      if (ag) {
        ag.status = 'retrying';
        ag.attempt = d.attempt || ag.attempt;
        ag.retry_next_model = d.to || '';
        ag.retry_wait_until = d.wait_until || null;
        ag.failure_kind = d.failure_kind || ag.failure_kind;
        renderAgents();
      }
      toast(`${ag ? ag.name : aid}: switching ${C.shortModelName(d.from)} -> ${C.shortModelName(d.to)}`);
    });

    es.addEventListener('agent.log', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || !d.agent_id) return;
      const ag = (app.state.agents || []).find((a) => a.id === d.agent_id);
      if (!ag) return;
      const chunkLines = String(d.chunk || '').split(/\r?\n/);
      ag.logs = (ag.logs || []).concat(chunkLines).slice(-2000);
      ag.log_count = (ag.log_count || 0) + chunkLines.length;
      if (d.last_activity_ts) ag.last_activity_ts = d.last_activity_ts;
      const pre = document.querySelector(`pre.agent-log[data-log-for="${ag.id}"]`);
      if (pre) {
        pre.textContent = ag.logs.join('\n');
        if (!app.userPausedScroll[ag.id]) pre.scrollTop = pre.scrollHeight;
      }
      const meta = document.querySelector(`[data-log-meta-for="${ag.id}"]`);
      if (meta) {
        meta.textContent = `Log (${Math.min(2000, ag.logs.length)}/${ag.log_count} lines)`;
      }
      const lastOut = document.querySelector(`[data-last-out-for="${ag.id}"]`);
      if (lastOut) lastOut.textContent = '· last output 0s ago';
    });

    es.addEventListener('comp.result', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state) return;
      noteSseSeq(d);
      app.state.comp_result = d.comp_result || null;
      if (d.comp_report) app.state.comp_report = d.comp_report;
      app.outputTab = d.output_tab || 'verdict';
      renderOutput();
    });

    es.addEventListener('output.ready', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state) return;
      noteSseSeq(d);
      app.state.output = d.output || app.state.output;
      app.state.run_state = d.run_state || app.state.run_state;
      app.state.banner_error = d.banner_error || null;
      if (d.brain_stage) app.state.brain.stage = d.brain_stage;
      app.outputTab = 'final';
      renderAll();
    });

    es.addEventListener('error', (ev) => {
      if (ev.data) {
        const d = JSON.parse(ev.data || '{}');
        showError(d.message || 'Worker error', 'Inspect log or retry');
      }
    });
  }

  // ---------- Event Bindings & Keyboard Shortcuts ----------
  function bindEvents() {
    $('brain-form')?.addEventListener('submit', (e) => { e.preventDefault(); submitBrainPrompt(); });
    $('brain-input')?.addEventListener('input', () => handleAtTyping());
    $('brain-input')?.addEventListener('keydown', (e) => {
      if (app.atMatches.length) {
        if (e.key === 'ArrowDown') { e.preventDefault(); app.atIndex = (app.atIndex + 1) % app.atMatches.length; renderAtMenu(); return; }
        if (e.key === 'ArrowUp') { e.preventDefault(); app.atIndex = (app.atIndex - 1 + app.atMatches.length) % app.atMatches.length; renderAtMenu(); return; }
        if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); pickAtMatch(app.atMatches[app.atIndex].path); return; }
        if (e.key === 'Escape') { e.preventDefault(); hideAtMenu(); return; }
      }
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); submitBrainPrompt(); }
    });

    // Drag & drop OS files onto Brain pane
    const brainPane = $('pane-brain');
    if (brainPane) {
      brainPane.addEventListener('dragover', (e) => { e.preventDefault(); brainPane.classList.add('is-dragover'); });
      brainPane.addEventListener('dragleave', () => brainPane.classList.remove('is-dragover'));
      brainPane.addEventListener('drop', async (e) => {
        e.preventDefault();
        brainPane.classList.remove('is-dragover');
        const files = Array.from(e.dataTransfer?.files || []);
        for (const f of files.slice(0, 5)) {
          if (f.size > 524288) {
            showError(`File exceeds 512 KB upload limit (${formatBytes(f.size)})`, `Skipped ${f.name}`);
            continue;
          }
          try {
            const buf = await f.arrayBuffer();
            const b64 = arrayBufferToBase64(buf);
            await postJson('/api/context/upload', { filename: f.name, content_b64: b64 });
            renderContextTray();
            toast(`Attached ${f.name} to Context`);
          } catch (err) {
            showError(err.message, `Skipped ${f.name}`);
          }
        }
      });
    }

    $('context-clear-btn')?.addEventListener('click', async () => {
      try {
        await postJson('/api/context/clear', {}, $('context-clear-btn'));
        renderContextTray();
        toast('Cleared attached context');
      } catch (err) { showError(err.message); }
    });

    $('context-add-btn')?.addEventListener('click', () => {
      const cur = (app.state?.brain?.context_files || []).map((c) => c.path);
      openFsPicker({
        title: 'Attach Context Files or Folders',
        initial: cur,
        confirmLabel: 'Attach selected',
        onConfirm: async (paths, btn) => {
          try {
            const existing = new Set(cur);
            const toAdd = paths.filter((p) => !existing.has(p));
            const toRemove = cur.filter((p) => !paths.includes(p));
            if (toAdd.length) await postJson('/api/context/attach', { paths: toAdd }, btn);
            for (const rem of toRemove) {
              await postJson('/api/context/detach', { path: rem }, btn);
            }
            renderContextTray();
          } catch (err) { showError(err.message); }
        },
      });
    });

    $('project-select')?.addEventListener('change', async (e) => {
      const val = e.target.value;
      if (val === '__add__') {
        e.target.value = app.state?.cwd || '';
        openDirModal(app.state?.cwd || '');
        return;
      }
      if (!val) return;
      try {
        await postJson('/api/project', { cwd: val });
        renderAll();
        toast(`Switched project to ${app.state?.project_name || ''}`);
      } catch (err) {
        renderAll();
        showError(err.message, 'Choose another directory');
      }
    });

    qa('[data-comp]').forEach((btn) => btn.addEventListener('click', async () => {
      const mode = btn.getAttribute('data-comp');
      try {
        await postJson('/api/comp/mode', { mode }, btn);
        renderTopbar();
        renderOutput();
      } catch (err) {
        showError(err.message, 'Retry mode switch');
      }
    }));

    $('add-agent-btn')?.addEventListener('click', async () => {
      try {
        const res = await postJson('/api/agent/add', {}, $('add-agent-btn'));
        if (res.agent && !app.state.agents.some((a) => a.id === res.agent.id)) app.state.agents.push(res.agent);
        renderAgents();
        toast(`${res.agent?.name || 'Agent'} added`);
      } catch (err) {
        showError(err.message, 'Retry adding agent');
      }
    });

    $('stop-all-btn')?.addEventListener('click', () => {
      postJson('/api/stop', {}, $('stop-all-btn')).then(() => { renderAll(); toast('Stopped active tasks'); }).catch((e) => showError(e.message));
    });

    $('theme-toggle')?.addEventListener('click', () => {
      const cur = document.documentElement.getAttribute('data-theme') || 'dark';
      applyTheme(cur === 'dark' ? 'light' : 'dark');
    });

    $('brain-drawer-btn')?.addEventListener('click', () => toggleBrainDrawer());
    $('brain-drawer-close')?.addEventListener('click', () => toggleBrainDrawer(false));
    $('brain-backdrop')?.addEventListener('click', () => toggleBrainDrawer(false));

    $('brain-mode-select')?.addEventListener('change', async (e) => {
      try {
        await postJson('/api/brain/config', { mode: e.target.value });
        renderAll();
      } catch (err) {
        renderAll();
        showError(err.message, 'Retry Brain mode change');
      }
    });

    $('brain-model-select')?.addEventListener('change', async (e) => {
      try {
        await postJson('/api/brain/config', { model: e.target.value });
        renderBrainPane();
        toast(`Brain model set to ${app.state?.brain?.model || e.target.value}`);
      } catch (err) {
        renderBrainPane();
        showError(err.message, 'Retry model change');
      }
    });

    $('run-state-chip')?.addEventListener('click', () => {
      if (app.runStatusReason) toast(app.runStatusReason, { duration: 8000 });
    });
    $('run-state-chip')?.addEventListener('keydown', (e) => {
      if ((e.key === 'Enter' || e.key === ' ') && app.runStatusReason) {
        e.preventDefault();
        toast(app.runStatusReason, { duration: 8000 });
      }
    });
    $('degraded-chip')?.addEventListener('click', () => {
      const list = Array.isArray(app.state?.degraded) ? app.state.degraded : [];
      if (list.length) toast(list.map((d) => `[${d.source}] ${d.message}`).join(' | '), { duration: 8000 });
    });

    const settingsBtn = $('brain-settings-btn');
    const settingsPop = $('brain-settings-popover');
    if (settingsBtn && settingsPop) {
      settingsBtn.addEventListener('click', (e) => {
        e.stopPropagation();
        const nextOpen = settingsPop.hidden;
        settingsPop.hidden = !nextOpen;
        settingsBtn.setAttribute('aria-expanded', nextOpen ? 'true' : 'false');
      });
      document.addEventListener('click', (e) => {
        if (!settingsPop.hidden && !settingsPop.contains(e.target) && e.target !== settingsBtn) {
          settingsPop.hidden = true;
          settingsBtn.setAttribute('aria-expanded', 'false');
        }
      });
    }

    $('auto-approve-switch')?.addEventListener('click', async () => {
      try {
        const next = !app.state?.auto_approve;
        await postJson('/api/brain/config', { auto_approve: next }, $('auto-approve-switch'));
        renderBrainPane();
      } catch (err) { showError(err.message); }
    });

    $('auto-retry-switch')?.addEventListener('click', async () => {
      try {
        const next = !app.state?.auto_retry;
        await postJson('/api/brain/config', { auto_retry: next }, $('auto-retry-switch'));
        renderBrainPane();
      } catch (err) { showError(err.message); }
    });

    qa('[data-opt-mode]').forEach((btn) => {
      btn.addEventListener('click', async () => {
        const mode = btn.getAttribute('data-opt-mode');
        if (!mode) return;
        try {
          await postJson('/api/brain/config', { optimizer_mode: mode }, btn);
          renderBrainPane();
          toast(`Optimizer mode: ${mode}`);
        } catch (err) { showError(err.message, 'Retry optimizer setting'); }
      });
    });

    const bindTimeoutSel = (id, key, isIdle) => {
      $(id)?.addEventListener('change', async (e) => {
        const num = Number(e.target.value);
        try {
          const body = isIdle ? { idle_timeout_sec: num } : { timeouts: { [key]: num } };
          await postJson('/api/brain/config', body, $(id));
          renderBrainPane();
          toast(`Updated timeout setting`);
        } catch (err) { showError(err.message); }
      });
    };
    bindTimeoutSel('set-timeout-fast', 'fast', false);
    bindTimeoutSel('set-timeout-reasoning', 'reasoning', false);
    bindTimeoutSel('set-timeout-idle', 'idle_timeout_sec', true);
    $('set-resume-partial')?.addEventListener('change', async (e) => {
      try {
        await postJson('/api/brain/config', { resume_partial: e.target.value }, $('set-resume-partial'));
        renderBrainPane();
        toast(`Partial work policy: ${e.target.value}`);
      } catch (err) { showError(err.message); }
    });

    $('save-brain-override-btn')?.addEventListener('click', async () => {
      const chosen = $('brain-model-select')?.value || '';
      if (!chosen) return;
      try {
        const res = await postJson('/api/models', { brain: chosen }, $('save-brain-override-btn'));
        if (app.state) {
          app.state.models = Object.assign({}, app.state.models || {}, {
            tiers: res.tiers || (app.state.models && app.state.models.tiers) || {},
            tier_sources: res.tier_sources || (app.state.models && app.state.models.tier_sources) || {},
          });
        }
        renderBrainPane();
        toast(`Saved ${C.shortModelName(chosen)} to .agent-orch/overrides.yaml`);
      } catch (err) { showError(err.message, 'Retry saving model override'); }
    });

    $('brain-resend-btn')?.addEventListener('click', async () => {
      try {
        await postJson('/api/brain/resend', {}, $('brain-resend-btn'));
        renderBrainPane();
        toast('Resent verdict to Brain...');
      } catch (err) { showError(err.message); }
    });

    $('brain-recheck-btn')?.addEventListener('click', async () => {
      try {
        await postJson('/api/brain/config', { mode: 'auto', simulate_unlink: false }, $('brain-recheck-btn'));
        renderAll();
      } catch (err) {
        showError(err.message, 'Antigravity still unavailable');
      }
    });

    $('brain-handoff-btn')?.addEventListener('click', async () => {
      try {
        const res = await postJson('/api/brain/config', { action: 'handoff' }, $('brain-handoff-btn'));
        if (res.ok) {
          toast(`Sent to Antigravity; the reply appears in the IDE, not here (${res.conversation_id})`);
        } else {
          openHandoffModal(
            'Handoff Failed — Copyable Summary',
            `Delivery failed: ${res.error || 'Antigravity unavailable'}. Copy this state package manually:`,
            res.copyable_summary || '',
          );
        }
      } catch (err) {
        showError(err.message, 'Using Standalone Brain');
      }
    });

    qa('[data-out-tab]').forEach((btn) => btn.addEventListener('click', () => setOutputTab(btn.getAttribute('data-out-tab'))));
    qa('[data-mobile-tab]').forEach((btn) => btn.addEventListener('click', () => setMobileView(btn.getAttribute('data-mobile-tab'))));

    $('out-copy-btn')?.addEventListener('click', async () => {
      const txt = (app.state?.output?.final_text) || (app.state?.output?.verdict) || '';
      if (!txt) return;
      try { await navigator.clipboard.writeText(txt); toast('Copied output'); } catch (_) { showError('Clipboard denied', 'Select and copy manually'); }
    });

    $('out-save-btn')?.addEventListener('click', async () => {
      try {
        const res = await postJson('/api/output/save', {}, $('out-save-btn'));
        toast(`Saved output to ${res.path}`);
      } catch (err) {
        showError(err.message, 'Retry save');
      }
    });

    $('out-send-brain-btn')?.addEventListener('click', async () => {
      const sum = app.state?.output?.verdict || app.state?.output?.final_text || '';
      if (!sum) return;
      await submitBrainPrompt(`Review this output and suggest improvements or confirm done: ${sum}`, $('out-send-brain-btn'));
    });

    $('out-apply-btn')?.addEventListener('click', openApplyModal);
    $('apply-close-btn')?.addEventListener('click', closeApplyModal);
    $('apply-cancel-btn')?.addEventListener('click', closeApplyModal);
    $('apply-confirm-btn')?.addEventListener('click', async () => {
      try {
        const forceFailed = Boolean($('apply-force-failed-cb')?.checked);
        const overwriteFiles = qa('.apply-overwrite-cb:checked').map((cb) => cb.value);
        const res = await postJson(
          '/api/output/apply',
          { confirmed: true, force_failed: forceFailed, overwrite_files: overwriteFiles },
          $('apply-confirm-btn'),
        );
        app.state.output = res.output;
        closeApplyModal();
        renderOutput();
        const bak = res.backup_dir ? ` (backup: ${res.backup_dir})` : '';
        toast(`Applied ${(res.applied || []).length} file(s) to workspace${bak}`);
      } catch (err) {
        if (err && err.status === 409 && err.data && Array.isArray(err.data.modified_files)) {
          await openApplyModal();
        }
        showError(err.message, 'Review confirmation options and retry');
      }
    });

    $('confirm-close-btn')?.addEventListener('click', closeConfirmModal);
    $('confirm-cancel-btn')?.addEventListener('click', closeConfirmModal);
    $('confirm-ok-btn')?.addEventListener('click', async () => {
      const cb = app.confirmCallback;
      closeConfirmModal();
      if (cb) await cb();
    });

    $('dir-close-btn')?.addEventListener('click', closeDirModal);
    $('fs-picker-close-btn')?.addEventListener('click', closeFsPicker);
    $('handoff-close-btn')?.addEventListener('click', closeHandoffModal);
    $('handoff-dismiss-btn')?.addEventListener('click', closeHandoffModal);
    $('handoff-copy-btn')?.addEventListener('click', async () => {
      const txt = $('handoff-summary-pre')?.textContent || '';
      try { await navigator.clipboard.writeText(txt); toast('Copied handoff package'); } catch (_) { showError('Clipboard denied'); }
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        if (!$('apply-modal').hidden) { closeApplyModal(); return; }
        if (!$('confirm-modal').hidden) { closeConfirmModal(); return; }
        if (!$('dir-modal').hidden) { closeDirModal(); return; }
        if (!$('fs-picker-modal').hidden) { closeFsPicker(); return; }
        if (!$('handoff-modal').hidden) { closeHandoffModal(); return; }
        if (app.maximizedAgentId) { app.maximizedAgentId = null; renderAgents(); return; }
        if (app.drawerOpen) { toggleBrainDrawer(false); return; }
      }
      if (!(e.ctrlKey || e.metaKey)) return;
      if (e.key === '1') { e.preventDefault(); $('slot-a1')?.focus(); }
      else if (e.key === '2') { e.preventDefault(); $('slot-a2')?.focus(); }
      else if (e.key === '3') { e.preventDefault(); $('slot-a3')?.focus(); }
      else if (e.key.toLowerCase() === 'o') { e.preventDefault(); $('pane-output')?.focus(); }
      else if (e.key.toLowerCase() === 'b') {
        e.preventDefault();
        if (window.innerWidth < 1100) toggleBrainDrawer();
        else $('brain-input')?.focus();
      } else if (e.key === '.') {
        e.preventDefault();
        $('stop-all-btn')?.click();
      }
    });
  }

  async function boot() {
    applyTheme(lsGet(THEME_KEY));
    initGapSplitters();
    bindEvents();
    app.elapsedTimer = window.setInterval(() => {
      if (!app.state) return;
      const now = Date.now() / 1000;
      (app.state.agents || []).forEach((a) => {
        if (!IS_DEMO && a.status === 'running' && a.started_at) {
          a.duration_sec = Math.max(0, now - a.started_at);
          const el = document.querySelector(`[data-elapsed-for="${a.id}"]`);
          if (el) {
            const lim = Number(a.timeout_limit || 0);
            el.textContent = lim > 0 ? `${Math.round(a.duration_sec)}s / ${lim}s` : `${a.duration_sec.toFixed(1)}s`;
          }
          const lo = document.querySelector(`[data-last-out-for="${a.id}"]`);
          if (lo && a.last_activity_ts) {
            lo.textContent = `· last output ${Math.max(0, Math.round(now - Number(a.last_activity_ts)))}s ago`;
          }
        }
        if (a.status === 'retrying' && a.retry_wait_until) {
          const cd = document.querySelector(`[data-countdown-for="${a.id}"]`);
          if (cd) {
            const rem = Math.max(0, Math.ceil(Number(a.retry_wait_until) - now));
            cd.textContent = `Rate limit · Retrying in ${rem}s`;
          }
        }
      });
      if (IS_DEMO) return;
      const elChip = $('run-elapsed-chip');
      if (elChip && app.state.run_started_at && ['Clarifying', 'Planning', 'Running', 'Comparing'].includes(app.state.run_state)) {
        const limSec = Number(app.state.limits?.max_total_run_sec || 1800);
        const elapsed = Math.max(0, Math.round(now - Number(app.state.run_started_at)));
        elChip.textContent = `${elapsed}s / ${limSec}s`;
        elChip.hidden = false;
      }
    }, 500);
    try {
      await loadState(true);
    } catch (err) {
      showError(err.message, 'Ensure ui_server is running on 127.0.0.1');
    }
    connectSSE();
  }

  boot();
})();

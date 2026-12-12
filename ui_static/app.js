(() => {
  'use strict';

  const C = window.OrchComp;
  const $ = (id) => document.getElementById(id);
  const qa = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  const LAYOUT_KEY = 'agent-orch-split-v2';
  const THEME_KEY = 'agent-orch-theme-v1';
  const STEPS = ['Clarify', 'Plan', 'Dispatch', 'Review', 'Final'];
  const IS_DEMO = new URLSearchParams(window.location.search).get('demo') === '1';

  const app = {
    state: null,
    outputTab: 'final',
    maximizedAgentId: null,
    swappedIntoA3: null,
    userPausedScroll: {},
    unreadBrainCount: 0,
    drawerOpen: false,
    es: null,
    reconnectDelay: 1000,
    reconnectTimer: 0,
    elapsedTimer: 0,
    busy: false,
    toastTimer: 0,
  };

  function lsGet(key) {
    try { return window.localStorage.getItem(key); } catch (_) { return null; }
  }

  function lsSet(key, val) {
    try { window.localStorage.setItem(key, val); } catch (_) {}
  }

  function toast(msg) {
    const el = $('toast');
    const txt = $('toast-text');
    if (!el || !txt) return;
    txt.textContent = String(msg || '');
    el.hidden = false;
    window.clearTimeout(app.toastTimer);
    app.toastTimer = window.setTimeout(() => { el.hidden = true; }, 3200);
  }

  async function postJson(url, payload, triggerBtn) {
    if (triggerBtn) triggerBtn.disabled = true;
    try {
      const res = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
        body: JSON.stringify(payload || {}),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.error || `Request failed (${res.status})`);
      }
      return data;
    } finally {
      if (triggerBtn) triggerBtn.disabled = false;
    }
  }

  function showError(msg, nextAction) {
    toast(nextAction ? `${msg} — ${nextAction}` : msg);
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
      if (e.target !== grid || window.innerWidth < 1000) return;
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
      if (window.innerWidth < 1000) return;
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
        const opt = C.make('option', '', m);
        opt.value = m;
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

  // ---------- Rendering: Top Bar ----------
  function renderTopbar() {
    const st = app.state;
    if (!st) return;

    const projSel = $('project-select');
    if (projSel) {
      C.clearEl(projSel);
      (st.projects || []).forEach((p) => {
        const opt = C.make('option', '', p.name);
        opt.value = p.path;
        projSel.appendChild(opt);
      });
      projSel.value = st.cwd || '';
      projSel.title = st.cwd || st.project_name || '';
    }

    const runChip = $('run-state-chip');
    const runTxt = $('run-state-text');
    if (runChip && runTxt) {
      const kind = C.statusKind(st.run_state);
      runChip.setAttribute('data-kind', kind);
      const oldIcon = runChip.querySelector('svg');
      if (oldIcon) oldIcon.replaceWith(C.statusIcon(kind));
      runTxt.textContent = st.run_state || 'Idle';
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
      linkTxt.textContent = linked ? 'Antigravity linked' : 'Standalone';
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
      else if (att === 'agent-1') $('slot-a1')?.classList.add('needs-attention');
      else if (att === 'agent-2') $('slot-a2')?.classList.add('needs-attention');
      else if (att === 'agent-3') $('slot-a3')?.classList.add('needs-attention');
    }
  }

  // ---------- Rendering: Brain Pane ----------
  function renderBrainPane() {
    const st = app.state;
    if (!st) return;
    const b = st.brain || {};
    const link = b.link || {};

    const modeSel = $('brain-mode-select');
    if (modeSel) {
      modeSel.value = b.adapter_pref || 'auto';
      modeSel.title = modeSel.options[modeSel.selectedIndex]?.text || modeSel.value;
    }
    const modSel = $('brain-model-select');
    if (modSel) populateModelSelect(modSel, b.model, false);
    if ($('brain-handoff-btn')) $('brain-handoff-btn').disabled = !link.available;

    const fbBanner = $('brain-fallback-banner');
    const fbReason = $('brain-fallback-reason');
    if (fbBanner && fbReason) {
      const showFallback = !link.available;
      fbBanner.hidden = !showFallback;
      if (showFallback) {
        fbReason.textContent = `${link.reason || 'Link unavailable'} — using ${b.model || 'Standalone model'}`;
      }
    }

    const activeIdx = Math.max(0, STEPS.indexOf(b.stage || 'Clarify'));
    qa('#brain-stepper .step-item').forEach((li, idx) => {
      li.classList.toggle('is-done', idx < activeIdx || (st.run_state === 'Done' && idx <= activeIdx));
      li.classList.toggle('is-active', idx === activeIdx && st.run_state !== 'Done');
    });

    const msgBox = $('brain-messages');
    if (msgBox) {
      C.clearEl(msgBox);
      if (!(b.messages || []).length) {
        const welcome = C.make('div', 'msg msg-brain');
        welcome.appendChild(C.make('div', 'msg-meta', 'Brain'));
        welcome.appendChild(C.make('div', '', 'Describe a coding goal below. Trivial greetings stay local; tasks split into editable agent plans and verify automatically via comp.'));
        msgBox.appendChild(welcome);
      } else {
        (b.messages || []).forEach((m) => {
          const card = C.make('div', `msg msg-${m.sender || 'brain'}`);
          const who = m.sender === 'user' ? 'You' : (m.sender === 'system' ? 'Link notice' : 'Brain');
          card.appendChild(C.make('div', 'msg-meta', `${who} · ${m.ts || ''}`));
          card.appendChild(C.make('div', '', m.text || ''));
          msgBox.appendChild(card);
        });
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
        const hdr = C.make('div', 'pane-head-left');
        hdr.appendChild(C.make('strong', '', plan.approved ? 'Approved Plan' : 'Proposed Plan'));
        planCard.appendChild(hdr);

        const editedRows = plan.rows.map((r) => Object.assign({}, r));
        editedRows.forEach((row, idx) => {
          const rowBox = C.make('div', 'plan-row');
          const top = C.make('div', 'plan-row-top');

          const titleEl = C.make('span', 'editable-box', row.title || `Section ${idx + 1}`);
          titleEl.contentEditable = plan.approved ? 'false' : 'true';
          titleEl.setAttribute('role', 'textbox');
          titleEl.setAttribute('aria-label', `Plan row ${idx + 1} title`);
          titleEl.addEventListener('input', () => { row.title = titleEl.textContent.trim(); });

          const agSel = C.make('select', 'select-ctrl select-sm');
          agSel.setAttribute('aria-label', `Plan row ${idx + 1} agent`);
          (st.agents || []).forEach((a) => {
            const opt = C.make('option', '', a.name);
            opt.value = a.id;
            agSel.appendChild(opt);
          });
          agSel.value = row.agent_id || st.agents[0].id;
          agSel.title = agSel.value;
          agSel.disabled = !!plan.approved;
          agSel.addEventListener('change', () => { row.agent_id = agSel.value; agSel.title = agSel.value; });

          const rowModSel = C.make('select', 'select-ctrl select-sm');
          rowModSel.setAttribute('aria-label', `Plan row ${idx + 1} model`);
          populateModelSelect(rowModSel, row.model || 'Auto', true);
          rowModSel.disabled = !!plan.approved;
          rowModSel.addEventListener('change', () => { row.model = rowModSel.value; rowModSel.title = rowModSel.value; });

          top.appendChild(titleEl);
          top.appendChild(agSel);
          top.appendChild(rowModSel);
          rowBox.appendChild(top);

          const subEl = C.make('div', 'editable-box', row.subtask || '');
          subEl.contentEditable = plan.approved ? 'false' : 'true';
          subEl.setAttribute('role', 'textbox');
          subEl.setAttribute('aria-label', `Plan row ${idx + 1} subtask`);
          subEl.addEventListener('input', () => { row.subtask = subEl.textContent.trim(); });
          rowBox.appendChild(subEl);

          planCard.appendChild(rowBox);
        });

        const foot = C.make('div', 'pane-head-left');
        const autoBtn = C.make('button', 'btn btn-sm', `Auto-approve: ${st.auto_approve ? 'On' : 'Off'}`);
        autoBtn.type = 'button';
        autoBtn.setAttribute('aria-pressed', st.auto_approve ? 'true' : 'false');
        autoBtn.addEventListener('click', () => {
          st.auto_approve = !st.auto_approve;
          autoBtn.textContent = `Auto-approve: ${st.auto_approve ? 'On' : 'Off'}`;
          autoBtn.setAttribute('aria-pressed', st.auto_approve ? 'true' : 'false');
        });

        const appBtn = C.make('button', 'btn btn-sm btn-primary', plan.approved ? 'Running' : 'Approve & run');
        appBtn.type = 'button';
        appBtn.disabled = !!plan.approved;
        appBtn.addEventListener('click', async () => {
          try {
            const nextState = await postJson('/api/plan/approve', { rows: editedRows, auto_approve: st.auto_approve }, appBtn);
            app.state = nextState;
            renderAll();
          } catch (err) {
            showError(err.message, 'Review plan rows');
          }
        });

        foot.appendChild(autoBtn);
        foot.appendChild(appBtn);
        planCard.appendChild(foot);
      }
    }

    const sc = $('brain-scroll');
    if (sc) sc.scrollTop = sc.scrollHeight;
  }

  // ---------- Rendering: Agent Panes ----------
  function renderAgentCard(container, agent, extraAgentsBar) {
    if (!container) return;
    C.clearEl(container);
    if (!agent) return;

    const st = app.state || {};
    const planApproved = Boolean(st.brain && st.brain.plan && st.brain.plan.approved);
    const isRunning = agent.status === 'running';
    const isFailed = ['fail', 'error', 'timeout', 'blocked'].includes(agent.status);
    const isMax = app.maximizedAgentId === agent.id;
    container.classList.toggle('is-maximized', isMax);
    container.dataset.agentId = agent.id;

    // Header
    const head = C.make('header', 'pane-head');
    const left = C.make('div', 'pane-head-left');
    left.appendChild(C.make('h2', 'pane-title', agent.name));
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
    const stKind = C.statusKind(agent.status);
    right.appendChild(C.makeStatusChip(stKind, (agent.status || 'idle').toUpperCase()));
    const elEl = C.make('span', 'elapsed', `${Number(agent.duration_sec || 0).toFixed(1)}s`);
    elEl.dataset.elapsedFor = agent.id;
    right.appendChild(elEl);

    head.appendChild(left);
    head.appendChild(right);
    container.appendChild(head);

    // Body (flex:1; min-height:0; overflow:auto)
    const body = C.make('div', 'pane-body');
    if (!agent.assigned && agent.status === 'idle' && !(agent.subtask || '').trim()) {
      const empty = C.make('div', 'agent-empty');
      empty.appendChild(C.make('strong', '', 'Waiting for a plan'));
      empty.appendChild(C.make('span', '', 'Send a goal in the Brain pane on the right to assign work here.'));
      body.appendChild(empty);
    } else {
      const subBox = C.make('div', 'editable-box', agent.subtask || '');
      subBox.contentEditable = isRunning ? 'false' : 'true';
      subBox.setAttribute('role', 'textbox');
      subBox.setAttribute('aria-label', `${agent.name} subtask`);
      subBox.addEventListener('blur', async () => {
        const nextTxt = subBox.textContent.trim();
        if (!isRunning && nextTxt !== (agent.subtask || '').trim()) {
          try {
            await postJson(`/api/agent/${encodeURIComponent(agent.id)}/subtask`, { subtask: nextTxt });
            agent.subtask = nextTxt;
          } catch (err) {
            showError(err.message, 'Edit skipped');
          }
        }
      });
      body.appendChild(subBox);

      const logWrap = C.make('div', 'log-wrap');
      const bar = C.make('div', 'log-toolbar');
      const lineTotal = agent.log_count || (agent.logs || []).length;
      const metaSpan = C.make('span', '', `Log (${Math.min(2000, (agent.logs || []).length)}/${lineTotal} lines)`);
      metaSpan.dataset.logMetaFor = agent.id;

      const actionsWrap = C.make('div', 'log-toolbar-actions');
      const jumpBtn = C.make('button', 'btn btn-sm btn-primary', 'Jump to latest');
      jumpBtn.type = 'button';
      jumpBtn.hidden = !app.userPausedScroll[agent.id];

      const dl = C.make('a', '', 'Download full log');
      dl.href = `/api/agent/${encodeURIComponent(agent.id)}/log`;
      dl.download = `${agent.id}.log`;

      actionsWrap.appendChild(jumpBtn);
      actionsWrap.appendChild(dl);
      bar.appendChild(metaSpan);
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
      const vText = vCode === null || vCode === undefined ? 'Verify: not run' : (vCode === 0 ? 'Verify: pass' : `Verify: fail (${vCode})`);
      const vKind = vCode === null || vCode === undefined ? 'idle' : (vCode === 0 ? 'pass' : 'fail');
      filesRow.appendChild(C.makeStatusChip(vKind, vText));

      const oosSet = new Set(agent.out_of_scope_files || []);
      (agent.files_changed || []).forEach((f) => {
        const p = C.make('span', 'pill' + (oosSet.has(f) ? ' is-oos' : ''), oosSet.has(f) ? `${f} (oos)` : f);
        p.title = f;
        filesRow.appendChild(p);
      });
      body.appendChild(filesRow);
    }
    container.appendChild(body);

    if (extraAgentsBar) {
      container.appendChild(extraAgentsBar);
    }

    // Footer (ONLY inside agent cards)
    const foot = C.make('footer', 'pane-foot');
    const btns = C.make('div', 'btn-row');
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
      const retryBtn = C.make('button', 'btn btn-sm', 'Retry with feedback');
      retryBtn.type = 'button';
      retryBtn.title = agent.retry_feedback ? `Prefilled: ${agent.retry_feedback}` : 'Retry this agent only';
      retryBtn.addEventListener('click', () => retrySingleAgent(agent.id, agent.retry_feedback || '', retryBtn));
      btns.appendChild(retryBtn);

      if (agent.retry_feedback) {
        const fb = C.make('span', 'feedback-preview', agent.retry_feedback);
        fb.title = agent.retry_feedback;
        btns.appendChild(fb);
      }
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

  function renderAgents() {
    const st = app.state;
    if (!st) return;
    const grid = $('workspace-grid');
    if (grid) grid.classList.toggle('has-maximized', Boolean(app.maximizedAgentId));

    const list = st.agents || [];
    const a1 = list[0] || null;
    const a2 = list[1] || null;
    const swapped = app.swappedIntoA3 ? list.find((a) => a.id === app.swappedIntoA3) : null;
    const a3 = swapped || list[2] || null;

    let extraBar = null;
    const shownIds = new Set([a1?.id, a2?.id, a3?.id].filter(Boolean));
    const extras = list.filter((a) => !shownIds.has(a.id) || (list.length > 3 && a.id === 'agent-3' && swapped));
    if (extras.length) {
      extraBar = C.make('div', 'more-agents-strip');
      extraBar.setAttribute('aria-label', 'More agents');
      extraBar.appendChild(C.make('span', '', 'More agents:'));
      extras.forEach((ag) => {
        const btn = C.make('button', 'btn btn-sm', `${ag.name} (${ag.status})`);
        btn.type = 'button';
        btn.addEventListener('click', () => {
          app.swappedIntoA3 = ag.id === 'agent-3' ? null : ag.id;
          renderAgents();
        });
        extraBar.appendChild(btn);
      });
    }

    renderAgentCard($('slot-a1'), a1, null);
    renderAgentCard($('slot-a2'), a2, null);
    renderAgentCard($('slot-a3'), a3, extraBar);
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
      const kind = !comp ? 'idle' : (comp.overall === 'PASS' ? 'pass' : 'fail');
      sumBadge.setAttribute('data-kind', kind);
      const oldIcon = sumBadge.querySelector('svg');
      if (oldIcon) oldIcon.replaceWith(C.statusIcon(kind));
      sumTxt.textContent = !comp ? 'Waiting' : `${comp.mode.toUpperCase()} · ${comp.overall}`;
    }

    const errBanner = $('output-error-banner');
    if (errBanner) {
      const be = st.banner_error;
      errBanner.hidden = !be;
      if (be) {
        $('output-error-title').textContent = `${be.agent_name || 'Agent'} needs attention`;
        $('output-error-detail').textContent = be.reason || '';
        $('banner-retry-btn').onclick = () => retrySingleAgent(be.agent_id, be.reason || '', $('banner-retry-btn'));
      }
    }

    const pFinal = $('out-panel-final');
    if (pFinal) {
      C.clearEl(pFinal);
      pFinal.appendChild(C.make('pre', 'pre-block', out.final_text || 'No output yet.'));
    }

    C.renderVerdict($('out-panel-verdict'), comp, {
      onRetryAgent: (aid, fb) => retrySingleAgent(aid, fb),
      onSelectWinner: async (aid) => {
        try {
          app.state = await postJson('/api/comp/mode', { mode: 'race', select_winner: aid });
          renderOutput();
          toast('Selected Race winner; click Apply to workspace to write files.');
        } catch (err) {
          showError(err.message, 'Retry selecting candidate');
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
      const ready = Boolean(comp && ['Done', 'Error'].includes(st.run_state) && (out.apply_files || []).length);
      applyBtn.hidden = !ready;
      applyBtn.disabled = !ready;
      applyBtn.textContent = out.applied ? 'Applied' : 'Apply to workspace';
    }
    setOutputTab(app.outputTab);
  }

  function renderAll() {
    renderTopbar();
    renderBrainPane();
    renderAgents();
    renderOutput();
  }

  // ---------- Actions ----------
  async function submitBrainPrompt(explicitPrompt, triggerBtn) {
    const input = $('brain-input');
    const text = (explicitPrompt !== undefined ? explicitPrompt : (input ? input.value : '')).trim();
    if (!text || app.busy) return;
    app.busy = true;
    const btn = triggerBtn || $('brain-send-btn');
    try {
      const res = await postJson('/api/task', { prompt: text, auto_approve: app.state?.auto_approve }, btn);
      if (explicitPrompt === undefined && input) input.value = '';
      app.state = res;
      renderAll();
    } catch (err) {
      showError(err.message, 'Edit prompt and resend');
    } finally {
      app.busy = false;
    }
  }

  async function retrySingleAgent(agentId, feedback, triggerBtn) {
    if (!agentId) return;
    try {
      const res = await postJson(`/api/agent/${encodeURIComponent(agentId)}/retry`, { feedback: feedback || '' }, triggerBtn);
      app.state = res;
      renderAll();
      toast(`Retrying ${agentId}...`);
    } catch (err) {
      showError(err.message, 'Check agent subtask');
    }
  }

  function openApplyModal() {
    const files = (app.state && app.state.output && app.state.output.apply_files) || [];
    const list = $('apply-file-list');
    C.clearEl(list);
    files.forEach((f) => list.appendChild(C.make('li', '', f)));
    $('apply-modal').hidden = false;
    $('apply-confirm-btn').focus();
  }

  function closeApplyModal() {
    $('apply-modal').hidden = true;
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
    if (IS_DEMO) params.push('demo=1');
    if (refreshLink) params.push('refresh=1');
    const qs = params.length ? `?${params.join('&')}` : '';
    const res = await fetch(`/api/state${qs}`, { headers: { Accept: 'application/json' } });
    if (!res.ok) throw new Error(`Failed to load state (${res.status})`);
    app.state = await res.json();
    if (app.state.output && app.state.output.active_tab) {
      app.outputTab = app.state.output.active_tab;
    }
    renderAll();
    document.body.dataset.hydrated = IS_DEMO ? 'demo' : 'live';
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
      if (!app.state) return;
      app.state.run_state = d.run_state || app.state.run_state;
      app.state.attention_pane = d.attention_pane !== undefined ? d.attention_pane : app.state.attention_pane;
      if (d.brain_stage) app.state.brain.stage = d.brain_stage;
      if (d.brain_link) app.state.brain.link = d.brain_link;
      if (app.state.run_state === 'Comparing') app.outputTab = 'verdict';
      renderTopbar();
      renderBrainPane();
      renderOutput();
    });

    es.addEventListener('brain.message', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || !d.message) return;
      const msgs = app.state.brain.messages || [];
      if (!msgs.some((m) => m.id === d.message.id)) msgs.push(d.message);
      if (d.link) app.state.brain.link = d.link;
      if (window.innerWidth < 1000 && !app.drawerOpen) app.unreadBrainCount += 1;
      renderTopbar();
      renderBrainPane();
    });

    es.addEventListener('plan.proposed', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state) return;
      app.state.brain.plan = d.plan || null;
      app.state.brain.choice_chips = d.choice_chips || [];
      if (window.innerWidth < 1000 && !app.drawerOpen) app.unreadBrainCount += 1;
      renderTopbar();
      renderBrainPane();
    });

    es.addEventListener('agent.update', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || !d.agent) return;
      const idx = (app.state.agents || []).findIndex((a) => a.id === d.agent.id);
      if (idx >= 0) app.state.agents[idx] = d.agent;
      else app.state.agents.push(d.agent);
      renderAgents();
      renderTopbar();
    });

    es.addEventListener('agent.log', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state || !d.agent_id) return;
      const ag = (app.state.agents || []).find((a) => a.id === d.agent_id);
      if (!ag) return;
      const chunkLines = String(d.chunk || '').split(/\r?\n/);
      ag.logs = (ag.logs || []).concat(chunkLines).slice(-2000);
      ag.log_count = (ag.log_count || 0) + chunkLines.length;
      const pre = document.querySelector(`pre.agent-log[data-log-for="${ag.id}"]`);
      if (pre) {
        pre.textContent = ag.logs.join('\n');
        if (!app.userPausedScroll[ag.id]) pre.scrollTop = pre.scrollHeight;
      }
      const meta = document.querySelector(`[data-log-meta-for="${ag.id}"]`);
      if (meta) {
        meta.textContent = `Log (${Math.min(2000, ag.logs.length)}/${ag.log_count} lines)`;
      }
    });

    es.addEventListener('comp.result', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state) return;
      app.state.comp_result = d.comp_result || null;
      app.outputTab = d.output_tab || 'verdict';
      renderOutput();
    });

    es.addEventListener('output.ready', (ev) => {
      const d = JSON.parse(ev.data || '{}');
      if (!app.state) return;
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
    $('brain-input')?.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); submitBrainPrompt(); }
    });

    $('project-select')?.addEventListener('change', async (e) => {
      try {
        app.state = await postJson('/api/project', { cwd: e.target.value });
        renderAll();
        toast(`Switched project to ${app.state.project_name}`);
      } catch (err) {
        showError(err.message, 'Choose another directory');
      }
    });

    qa('[data-comp]').forEach((btn) => btn.addEventListener('click', async () => {
      const mode = btn.getAttribute('data-comp');
      try {
        app.state = await postJson('/api/comp/mode', { mode }, btn);
        renderTopbar();
        renderOutput();
      } catch (err) {
        showError(err.message, 'Retry mode switch');
      }
    }));

    $('add-agent-btn')?.addEventListener('click', async () => {
      try {
        const res = await postJson('/api/agent/add', {}, $('add-agent-btn'));
        if (res.agent) app.state.agents.push(res.agent);
        renderAgents();
        toast(`${res.agent?.name || 'Agent'} added to More agents drawer`);
      } catch (err) {
        showError(err.message, 'Retry adding agent');
      }
    });

    $('stop-all-btn')?.addEventListener('click', () => {
      postJson('/api/stop', {}, $('stop-all-btn')).then((st) => { app.state = st; renderAll(); toast('Stopped active tasks'); }).catch((e) => showError(e.message));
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
        app.state = await postJson('/api/brain/config', { mode: e.target.value });
        renderAll();
      } catch (err) {
        showError(err.message, 'Retry Brain mode change');
      }
    });

    $('brain-model-select')?.addEventListener('change', async (e) => {
      try {
        app.state = await postJson('/api/brain/config', { model: e.target.value });
        renderBrainPane();
        toast(`Brain model set to ${e.target.value}`);
      } catch (err) {
        showError(err.message, 'Retry model change');
      }
    });

    $('brain-recheck-btn')?.addEventListener('click', async () => {
      try {
        app.state = await postJson('/api/brain/config', { mode: 'auto', simulate_unlink: false }, $('brain-recheck-btn'));
        renderAll();
      } catch (err) {
        showError(err.message, 'Antigravity still unavailable');
      }
    });

    $('brain-handoff-btn')?.addEventListener('click', async () => {
      try {
        const res = await postJson('/api/brain/config', { action: 'handoff' }, $('brain-handoff-btn'));
        if (res.ok) toast(`Handed off to Antigravity (${res.conversation_id})`);
        else showError(res.error || 'Handoff unavailable', 'Using Standalone Brain');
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
        const res = await postJson('/api/output/apply', { confirmed: true }, $('apply-confirm-btn'));
        app.state.output = res.output;
        closeApplyModal();
        renderOutput();
        toast(`Applied ${(res.applied || []).length} file(s) to workspace`);
      } catch (err) {
        showError(err.message, 'Verify target files and retry');
      }
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        if (!$('apply-modal').hidden) { closeApplyModal(); return; }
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
        if (window.innerWidth < 1000) toggleBrainDrawer();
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
      if (!app.state || IS_DEMO) return;
      const now = Date.now() / 1000;
      (app.state.agents || []).forEach((a) => {
        if (a.status === 'running' && a.started_at) {
          a.duration_sec = Math.max(0, now - a.started_at);
          const el = document.querySelector(`[data-elapsed-for="${a.id}"]`);
          if (el) el.textContent = `${a.duration_sec.toFixed(1)}s`;
        }
      });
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

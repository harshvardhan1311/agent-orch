window.OrchComp = (() => {
  'use strict';

  const SVG_NS = 'http://www.w3.org/2000/svg';

  function make(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined && text !== null) el.textContent = String(text);
    return el;
  }

  function clearEl(el) {
    if (!el) return;
    while (el.firstChild) el.removeChild(el.firstChild);
  }

  function statusIcon(kind) {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('width', '12');
    svg.setAttribute('height', '12');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('aria-hidden', 'true');
    svg.classList.add('chip-icon');

    if (kind === 'pass' || kind === 'done' || kind === 'ok') {
      const p = document.createElementNS(SVG_NS, 'path');
      p.setAttribute('d', 'M3.5 8.5 6.5 11.5 12.5 4.5');
      p.setAttribute('fill', 'none');
      p.setAttribute('stroke', 'currentColor');
      p.setAttribute('stroke-width', '2');
      p.setAttribute('stroke-linecap', 'round');
      p.setAttribute('stroke-linejoin', 'round');
      svg.appendChild(p);
    } else if (kind === 'fail' || kind === 'error' || kind === 'timeout' || kind === 'stopped') {
      const p = document.createElementNS(SVG_NS, 'path');
      p.setAttribute('d', 'M4.5 4.5 11.5 11.5M11.5 4.5 4.5 11.5');
      p.setAttribute('fill', 'none');
      p.setAttribute('stroke', 'currentColor');
      p.setAttribute('stroke-width', '1.9');
      p.setAttribute('stroke-linecap', 'round');
      svg.appendChild(p);
    } else if (kind === 'warn' || kind === 'fallback' || kind === 'blocked') {
      const p = document.createElementNS(SVG_NS, 'path');
      p.setAttribute('d', 'M8 2.5 14 13H2L8 2.5Zm0 4v3m0 2h.01');
      p.setAttribute('fill', 'none');
      p.setAttribute('stroke', 'currentColor');
      p.setAttribute('stroke-width', '1.6');
      p.setAttribute('stroke-linecap', 'round');
      p.setAttribute('stroke-linejoin', 'round');
      svg.appendChild(p);
    } else {
      const c = document.createElementNS(SVG_NS, 'circle');
      c.setAttribute('cx', '8');
      c.setAttribute('cy', '8');
      c.setAttribute('r', '4');
      c.setAttribute('fill', 'currentColor');
      svg.appendChild(c);
    }
    return svg;
  }

  function trashIcon() {
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('width', '13');
    svg.setAttribute('height', '13');
    svg.setAttribute('viewBox', '0 0 16 16');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.6');
    svg.setAttribute('aria-hidden', 'true');
    const p = document.createElementNS(SVG_NS, 'path');
    p.setAttribute('d', 'M2.5 4.5h11M6 4.5V3h4v1.5M4.5 4.5l.6 8.5h5.8l.6-8.5');
    p.setAttribute('stroke-linecap', 'round');
    p.setAttribute('stroke-linejoin', 'round');
    svg.appendChild(p);
    return svg;
  }

  function makeStatusChip(kind, text) {
    const chip = make('span', 'status-chip');
    chip.setAttribute('data-kind', kind);
    chip.appendChild(statusIcon(kind));
    chip.appendChild(make('span', '', text));
    return chip;
  }

  function statusKind(raw) {
    const v = String(raw || '').toLowerCase();
    if (v === 'pass' || v === 'done' || v === 'ok') return 'pass';
    if (v === 'running' || v === 'comparing' || v === 'planning' || v === 'clarifying' || v === 'pending') return 'running';
    if (v === 'blocked' || v === 'fallback' || v === 'connecting' || v === 'needs attention') return 'warn';
    if (v === 'fail' || v === 'error' || v === 'timeout' || v === 'stopped') return 'fail';
    return 'idle';
  }

  function renderDiff(container, diffText) {
    clearEl(container);
    const raw = String(diffText || '').trim();
    if (!raw) {
      container.appendChild(make('div', 'pre-block', 'No diff captured yet.'));
      return;
    }
    const pre = make('pre', 'pre-block');
    raw.split('\n').forEach((line) => {
      const row = make('div', '', line);
      if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('diff ') || line.startsWith('@@')) {
        row.className = 'diff-meta';
      } else if (line.startsWith('+')) {
        row.className = 'diff-add';
      } else if (line.startsWith('-')) {
        row.className = 'diff-del';
      }
      pre.appendChild(row);
    });
    container.appendChild(pre);
  }

  function renderVerdict(container, comp, handlers) {
    clearEl(container);
    if (!comp) {
      container.appendChild(make('div', 'pre-block', 'No comparison verdict yet. Run an approved plan to compare worker results.'));
      return;
    }

    // 1. One header line: PASS / NEEDS ATTENTION / FAIL + one sentence
    const head = make('div', 'verdict-header');
    const overall = String(comp.overall || 'FAIL');
    const overallKind = overall === 'PASS' ? 'pass' : (overall === 'NEEDS ATTENTION' ? 'warn' : 'fail');
    head.appendChild(makeStatusChip(overallKind, overall));
    if (comp.staged_unverified && (comp.staged_files || []).length) {
      head.appendChild(make('span', 'pill is-oos', 'unverified'));
    }
    const sum = make('span', 'verdict-summary', comp.summary || '');
    sum.title = comp.summary || '';
    head.appendChild(sum);
    container.appendChild(head);

    const inlineDiffBox = make('div', 'diff-inline-box');
    inlineDiffBox.hidden = true;

    function openInlineDiff(title, diffTxt) {
      clearEl(inlineDiffBox);
      const top = make('div', 'pane-head-left');
      top.style.justifyContent = 'space-between';
      top.appendChild(make('strong', '', title));
      const closeBtn = make('button', 'btn btn-xs', 'Close diff');
      closeBtn.type = 'button';
      closeBtn.addEventListener('click', () => { inlineDiffBox.hidden = true; });
      top.appendChild(closeBtn);
      inlineDiffBox.appendChild(top);
      const inner = make('div', '');
      renderDiff(inner, diffTxt);
      inlineDiffBox.appendChild(inner);
      inlineDiffBox.hidden = false;
    }

    if (comp.mode === 'race') {
      const grid = make('div', 'race-grid');
      (comp.candidates || []).forEach((cand) => {
        const isWin = cand.agent_id === comp.winner_id;
        const card = make('div', 'race-card' + (isWin ? ' is-winner' : ''));

        const top = make('div', 'pane-head-left');
        top.appendChild(make('strong', '', `#${cand.rank} ${cand.name}`));
        top.appendChild(makeStatusChip(cand.verify_passed ? 'pass' : 'fail', cand.verify_passed ? 'PASS' : 'FAIL'));
        card.appendChild(top);

        const modPill = make('span', 'pill mono', cand.model_used || 'Auto');
        modPill.title = cand.model_used || 'Auto';
        card.appendChild(modPill);
        card.appendChild(make('div', '', `Score: ${cand.score} · +${cand.lines_added || 0}/-${cand.lines_deleted || 0} · ${cand.duration_sec}s`));

        const actions = make('div', 'btn-row');
        const useBtn = make('button', 'btn btn-xs' + (isWin ? ' btn-primary' : ''), isWin ? 'Selected' : 'Use this one');
        useBtn.type = 'button';
        useBtn.disabled = isWin;
        useBtn.addEventListener('click', () => handlers.onSelectWinner(cand.agent_id, useBtn));
        actions.appendChild(useBtn);

        const diffBtn = make('button', 'btn btn-xs', 'Review diff');
        diffBtn.type = 'button';
        diffBtn.addEventListener('click', () => openInlineDiff(`${cand.name} (${cand.model_used || 'Auto'})`, cand.diff || comp.diff || ''));
        actions.appendChild(diffBtn);

        if (!cand.verify_passed) {
          const retryBtn = make('button', 'btn btn-xs', 'Retry');
          retryBtn.type = 'button';
          retryBtn.addEventListener('click', () => handlers.onRetryAgent(cand.agent_id, cand.retry_feedback || '', retryBtn));
          actions.appendChild(retryBtn);
        }
        card.appendChild(actions);
        grid.appendChild(card);
      });
      container.appendChild(grid);
      container.appendChild(inlineDiffBox);
      return;
    }

    // 2. Compact table: one row per agent (name, status icon, files, verify, +/- lines, Review diff, Retry)
    const wrapA = make('div', 'table-scroll');
    const agentTable = make('table', 'comp-table');
    const colSpecs = ['18%', '18%', '17%', '13%', '34%'];
    const cg = document.createElement('colgroup');
    colSpecs.forEach((w) => {
      const col = document.createElement('col');
      col.style.width = w;
      cg.appendChild(col);
    });
    agentTable.appendChild(cg);

    const aHead = make('thead');
    const aTr = make('tr');
    ['Agent', 'Verify', 'Files', '+/-', 'Action'].forEach((h) => aTr.appendChild(make('th', '', h)));
    aHead.appendChild(aTr);
    agentTable.appendChild(aHead);

    const aBody = make('tbody');
    (comp.rows || []).forEach((row) => {
      const tr = make('tr');

      const nameTd = make('td');
      const nameWrap = make('span', 'pane-head-left');
      nameWrap.style.flexWrap = 'nowrap';
      nameWrap.appendChild(statusIcon(statusKind(row.status)));
      const nm = make('span', 'fs-name', row.name);
      nm.title = `${row.name} (${row.model_used || 'Auto'})`;
      nameWrap.appendChild(nm);
      nameTd.appendChild(nameWrap);
      tr.appendChild(nameTd);

      const vTd = make('td');
      vTd.appendChild(makeStatusChip(row.verify_passed ? 'pass' : 'fail', row.verify_passed ? 'PASS' : 'FAIL'));
      tr.appendChild(vTd);

      const filesTd = make('td');
      const fList = row.files || [];
      const fLabel = fList.length ? fList.join(', ') : 'none';
      const fPill = make('span', 'pill mono' + ((row.collision_files || []).length ? ' is-oos' : ''), `${fList.length} file${fList.length === 1 ? '' : 's'}`);
      fPill.title = fLabel;
      filesTd.appendChild(fPill);
      tr.appendChild(filesTd);

      const statTd = make('td');
      statTd.appendChild(make('span', 'mono', `+${row.lines_added || 0}/-${row.lines_deleted || 0}`));
      tr.appendChild(statTd);

      const actTd = make('td');
      const actRow = make('div', 'btn-row');
      actRow.style.flexWrap = 'nowrap';

      const diffBtn = make('button', 'btn btn-xs', 'Review diff');
      diffBtn.type = 'button';
      diffBtn.addEventListener('click', () => openInlineDiff(`${row.name} diff`, row.diff || comp.diff || ''));
      actRow.appendChild(diffBtn);

      if (!row.verify_passed || (row.collision_files || []).length) {
        const retryBtn = make('button', 'btn btn-xs', 'Retry');
        retryBtn.type = 'button';
        retryBtn.title = `Retry ${row.name}`;
        retryBtn.setAttribute('aria-label', `Retry ${row.name}`);
        retryBtn.addEventListener('click', () => handlers.onRetryAgent(row.agent_id, row.retry_feedback || '', retryBtn));
        actRow.appendChild(retryBtn);
      }
      actTd.appendChild(actRow);
      tr.appendChild(actTd);
      aBody.appendChild(tr);
    });
    agentTable.appendChild(aBody);
    wrapA.appendChild(agentTable);
    container.appendChild(wrapA);

    // 3. Conflicts section ONLY if conflicts exist (Keep A / Keep B / Ask Brain)
    const conflicts = comp.conflicts || [];
    if (conflicts.length) {
      const cBox = make('section', 'conflicts-box');
      cBox.setAttribute('aria-label', 'Merge conflicts');
      const cHead = make('div', 'pane-head-left');
      cHead.appendChild(makeStatusChip('warn', `${conflicts.length} Conflict(s)`));
      cHead.appendChild(make('span', '', 'Resolve before applying:'));
      cBox.appendChild(cHead);

      conflicts.forEach((c) => {
        const item = make('div', 'conflict-item');
        const info = make('div', 'pane-head-left');
        info.style.flexWrap = 'nowrap';
        info.style.minWidth = '0';
        const pathPill = make('span', 'pill mono', c.path);
        pathPill.title = `${c.path} (${c.agent_a_name} vs ${c.agent_b_name})`;
        info.appendChild(pathPill);
        if (c.resolution) info.appendChild(make('span', 'fs-meta', `Resolved (${c.resolution})`));

        const acts = make('div', 'btn-row conflict-actions');
        acts.style.flexWrap = 'nowrap';
        acts.style.flex = 'none';
        const viewBtn = make('button', 'btn btn-xs', 'Inspect');
        viewBtn.type = 'button';
        viewBtn.addEventListener('click', () => openInlineDiff(`Conflict: ${c.path}`, c.conflict_marked || c.version_a || ''));
        acts.appendChild(viewBtn);

        const keepABtn = make('button', 'btn btn-xs' + (c.resolution === 'keep_a' ? ' btn-primary' : ''), 'Keep A');
        keepABtn.type = 'button';
        keepABtn.title = `Keep ${c.agent_a_name || 'Agent A'} version`;
        keepABtn.addEventListener('click', () => handlers.onResolveConflict(c.path, 'keep_a', keepABtn));

        const keepBBtn = make('button', 'btn btn-xs' + (c.resolution === 'keep_b' ? ' btn-primary' : ''), 'Keep B');
        keepBBtn.type = 'button';
        keepBBtn.title = `Keep ${c.agent_b_name || 'Agent B'} version`;
        keepBBtn.addEventListener('click', () => handlers.onResolveConflict(c.path, 'keep_b', keepBBtn));

        const askBtn = make('button', 'btn btn-xs' + (c.resolution === 'brain' ? ' btn-primary' : ''), 'Ask Brain');
        askBtn.type = 'button';
        askBtn.addEventListener('click', () => handlers.onResolveConflict(c.path, 'brain', askBtn));

        acts.appendChild(keepABtn);
        acts.appendChild(keepBBtn);
        acts.appendChild(askBtn);

        item.appendChild(info);
        item.appendChild(acts);
        cBox.appendChild(item);
      });
      container.appendChild(cBox);
    }

    // 4. Inline diff drawer
    container.appendChild(inlineDiffBox);
  }

  return { make, clearEl, statusIcon, trashIcon, makeStatusChip, statusKind, renderDiff, renderVerdict };
})();

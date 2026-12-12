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
    if (v === 'blocked' || v === 'fallback' || v === 'connecting') return 'warn';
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

    const head = make('div', 'pane-head-left');
    head.style.marginBottom = '6px';
    const overallKind = comp.overall === 'PASS' ? 'pass' : 'fail';
    head.appendChild(makeStatusChip(overallKind, comp.overall === 'PASS' ? 'OVERALL PASS' : 'OVERALL FAIL'));
    head.appendChild(make('span', '', comp.summary || ''));
    container.appendChild(head);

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
        card.appendChild(make('div', '', `Score: ${cand.score} · ${cand.duration_sec}s`));
        card.appendChild(make('div', '', cand.notes || ''));

        const actions = make('div', 'btn-row');
        const useBtn = make('button', 'btn btn-sm' + (isWin ? ' btn-primary' : ''), isWin ? 'Selected' : 'Use this one');
        useBtn.type = 'button';
        useBtn.disabled = isWin;
        useBtn.addEventListener('click', () => handlers.onSelectWinner(cand.agent_id));
        actions.appendChild(useBtn);

        if (!cand.verify_passed) {
          const retryBtn = make('button', 'btn btn-sm', `Retry ${cand.name}`);
          retryBtn.type = 'button';
          retryBtn.addEventListener('click', () => handlers.onRetryAgent(cand.agent_id, cand.retry_feedback || ''));
          actions.appendChild(retryBtn);
        }
        card.appendChild(actions);
        grid.appendChild(card);
      });
      container.appendChild(grid);
      return;
    }

    const wrapA = make('div', 'table-scroll');
    const agentTable = make('table', 'comp-table');
    const colSpecs = ['16%', '18%', '19%', '29%', '18%'];
    const cg = document.createElement('colgroup');
    colSpecs.forEach((w) => {
      const col = document.createElement('col');
      col.style.width = w;
      cg.appendChild(col);
    });
    agentTable.appendChild(cg);

    const aHead = make('thead');
    const aTr = make('tr');
    ['Agent', 'Model', 'Verify', 'Files', 'Action'].forEach((h) => aTr.appendChild(make('th', '', h)));
    aHead.appendChild(aTr);
    agentTable.appendChild(aHead);

    const aBody = make('tbody');
    (comp.rows || []).forEach((row) => {
      const tr = make('tr');
      tr.appendChild(make('td', '', row.name));

      const mTd = make('td');
      const mShort = (row.model_used || '').split('/').pop() || 'Auto';
      const mPill = make('span', 'pill mono', mShort);
      mPill.title = row.model_used || 'Auto';
      mTd.appendChild(mPill);
      tr.appendChild(mTd);

      const vTd = make('td');
      vTd.appendChild(makeStatusChip(row.verify_passed ? 'pass' : 'fail', row.verify_passed ? 'PASS' : 'FAIL'));
      tr.appendChild(vTd);

      const filesTd = make('td');
      const fList = row.files || [];
      const colSet = new Set(row.collision_files || []);
      const fLabel = fList.length ? fList.join(', ') : 'none';
      const fPill = make('span', 'pill mono' + (colSet.size ? ' is-oos' : ''), colSet.size ? `Collision: ${fLabel}` : fLabel);
      fPill.title = fLabel;
      filesTd.appendChild(fPill);
      tr.appendChild(filesTd);

      const actTd = make('td');
      if (!row.verify_passed) {
        const retryBtn = make('button', 'btn btn-sm', 'Retry');
        retryBtn.type = 'button';
        retryBtn.title = `Retry ${row.name}`;
        retryBtn.setAttribute('aria-label', `Retry ${row.name}`);
        retryBtn.addEventListener('click', () => handlers.onRetryAgent(row.agent_id, row.retry_feedback || ''));
        actTd.appendChild(retryBtn);
      } else {
        actTd.appendChild(make('span', '', 'OK'));
      }
      tr.appendChild(actTd);
      aBody.appendChild(tr);
    });
    agentTable.appendChild(aBody);
    wrapA.appendChild(agentTable);
    container.appendChild(wrapA);

    const collisions = Object.entries(comp.collisions || {});
    if (collisions.length) {
      const warnRow = make('div', 'pane-head-left');
      warnRow.style.marginTop = '4px';
      warnRow.appendChild(makeStatusChip('warn', `${collisions.length} file collision(s)`));
      const names = collisions.map(([p, owners]) => `${p} (${owners.join(', ')})`).join('; ');
      const span = make('span', 'pill mono', names);
      span.title = names;
      warnRow.appendChild(span);
      container.appendChild(warnRow);
    }
  }

  return { make, clearEl, statusIcon, makeStatusChip, statusKind, renderDiff, renderVerdict };
})();

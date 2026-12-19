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

  function shortModelName(fullName, maxLen = 22) {
    const raw = String(fullName || '').trim();
    if (!raw || raw.toLowerCase() === 'auto') return 'Auto';
    const segs = raw.split('/').filter(Boolean);
    const tail = segs[segs.length - 1] || raw;
    if (tail.length <= maxLen) return tail;
    const headLen = Math.max(8, maxLen - 10);
    return `${tail.slice(0, headLen)}..${tail.slice(-7)}`;
  }

  function shortPath(rawPath, maxLen = 24) {
    const raw = String(rawPath || '').replace(/\\/g, '/').trim();
    if (!raw || raw.length <= maxLen) return raw;
    const parts = raw.split('/').filter(Boolean);
    const last = parts[parts.length - 1] || '';
    if (parts.length >= 2 && (parts[0].length + last.length + 5) <= maxLen) {
      return `${parts[0]}/.../${last}`;
    }
    const keepTail = Math.min(Math.max(8, last.length), maxLen - 10);
    const keepHead = Math.max(6, maxLen - keepTail - 3);
    return `${raw.slice(0, keepHead)}...${raw.slice(-keepTail)}`;
  }

  function statusKind(raw) {
    const v = String(raw || '').toLowerCase();
    if (v === 'pass' || v === 'done' || v === 'ok') return 'pass';
    if (v === 'running' || v === 'comparing' || v === 'planning' || v === 'clarifying' || v === 'reviewing' || v === 'pending') return 'running';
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
      const sharedTask = comp.prompt || handlers.activePrompt || '';
      if (sharedTask) {
        const taskRow = make('div', 'race-shared-task', `Task: ${sharedTask}`);
        taskRow.title = sharedTask;
        container.appendChild(taskRow);
      }
      const cands = comp.candidates || [];
      const topCand = cands[0];
      const whyTxt = comp.why_top || (topCand ? `Why #1 (${topCand.name}): ${topCand.verify_passed ? 'passed verification' : 'failed verification'}, ${topCand.duration_sec}s, +${topCand.lines_added || 0}/-${topCand.lines_deleted || 0} diff lines` : '');
      if (whyTxt) {
        const whyEl = make('div', 'race-why-line', whyTxt);
        whyEl.title = whyTxt;
        container.appendChild(whyEl);
      }
      const grid = make('div', 'race-grid');
      cands.forEach((cand) => {
        const isWin = cand.agent_id === comp.winner_id;
        const card = make('div', 'race-card' + (isWin ? ' is-winner' : ''));

        const top = make('div', 'pane-head-left');
        top.appendChild(make('strong', '', `#${cand.rank} ${cand.name}`));
        top.appendChild(makeStatusChip(cand.verify_passed ? 'pass' : 'fail', cand.verify_passed ? 'PASS' : 'FAIL'));
        card.appendChild(top);

        const modFull = cand.model_used || 'Auto';
        const modPill = make('span', 'pill mono', shortModelName(modFull));
        modPill.title = modFull;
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

    // 2. ONE "Needs attention (N)" panel unifying failing agents, out-of-scope warnings, and conflicts
    const conflicts = comp.conflicts || [];
    const issues = [];
    (comp.rows || []).forEach((row) => {
      if (!row.verify_passed && row.failure_kind !== 'blocked_by_dependency') {
        issues.push({ kind: 'fail_agent', row });
      }
      if ((row.out_of_scope || []).length) {
        issues.push({ kind: 'oos', row });
      }
    });
    const unresolvedConflicts = conflicts.filter((c) => !c.resolution);
    const resolvedConflicts = conflicts.filter((c) => Boolean(c.resolution));
    unresolvedConflicts.forEach((c) => issues.push({ kind: 'conflict', conflict: c }));
    if (comp.tamper_detected || (comp.tampered_files || []).length) {
      issues.unshift({ kind: 'tamper', files: comp.tampered_files || [] });
    }
    if (comp.integrated_verify_passed === false && !unresolvedConflicts.length && !(comp.rows || []).some((r) => !r.verify_passed)) {
      issues.push({ kind: 'int_verify' });
    }

    if (issues.length || resolvedConflicts.length) {
      const aPanel = make('section', 'attention-panel');
      aPanel.setAttribute('aria-label', 'Needs attention');
      const aHead = make('div', 'attention-head');
      if (issues.length) {
        aHead.appendChild(makeStatusChip('warn', `Needs attention (${issues.length})`));
        aHead.appendChild(make('span', 'fs-meta', 'Resolve issues or retry before applying:'));
      } else {
        aHead.appendChild(makeStatusChip('pass', `Conflicts resolved (${resolvedConflicts.length})`));
      }
      aPanel.appendChild(aHead);

      issues.forEach((iss) => {
        const item = make('div', 'attention-item');
        if (iss.kind === 'tamper') {
          const filesTxt = (iss.files || []).join(', ');
          const lbl = make('span', 'attention-text mono', `Needs attention: worker modified the real workspace${filesTxt ? ` (${filesTxt})` : ''}`);
          lbl.title = filesTxt || 'Real workspace changed outside Apply';
          item.appendChild(lbl);
        } else if (iss.kind === 'fail_agent') {
          const r = iss.row;
          const fk = String(r.failure_kind || '');
          const reasonMsg = fk === 'rate_limit'
            ? `${r.name} hit rate limit`
            : (fk === 'timeout' ? `${r.name} timed out` : `${r.name} failed verification`);
          const lbl = make('span', 'attention-text', reasonMsg);
          lbl.title = r.retry_feedback || reasonMsg;
          item.appendChild(lbl);
          const acts = make('div', 'btn-row');
          const actLabel = fk === 'rate_limit' ? 'Switch model / Retry' : (fk === 'timeout' ? 'Retry (10 min)' : 'Retry with feedback');
          const rBtn = make('button', 'btn btn-xs btn-primary', actLabel);
          rBtn.type = 'button';
          rBtn.addEventListener('click', () => handlers.onRetryAgent(r.agent_id, r.retry_feedback || '', rBtn, fk === 'timeout' ? { timeout_sec: 600 } : undefined));
          acts.appendChild(rBtn);
          item.appendChild(acts);
        } else if (iss.kind === 'oos') {
          const r = iss.row;
          const lbl = make('span', 'attention-text', `${r.name} touched out-of-scope: ${(r.out_of_scope || []).slice(0, 2).join(', ')}`);
          lbl.title = (r.out_of_scope || []).join(', ');
          item.appendChild(lbl);
          const acts = make('div', 'btn-row');
          const dBtn = make('button', 'btn btn-xs', 'Review diff');
          dBtn.type = 'button';
          dBtn.addEventListener('click', () => openInlineDiff(`${r.name} diff`, r.diff || comp.diff || ''));
          acts.appendChild(dBtn);
          item.appendChild(acts);
        } else if (iss.kind === 'int_verify') {
          const lbl = make('span', 'attention-text', `Integrated verification failed (exit ${comp.integrated_verify_code ?? '?'})`);
          item.appendChild(lbl);
          const acts = make('div', 'btn-row');
          if (typeof handlers.onOpenVerify === 'function') {
            const vBtn = make('button', 'btn btn-xs', 'View verify log');
            vBtn.type = 'button';
            vBtn.addEventListener('click', handlers.onOpenVerify);
            acts.appendChild(vBtn);
          }
          item.appendChild(acts);
        } else if (iss.kind === 'conflict') {
          const c = iss.conflict;
          const lbl = make('span', 'attention-text mono', `Conflict in ${c.path}`);
          lbl.title = `${c.path} (${c.agent_a_name} vs ${c.agent_b_name})`;
          item.appendChild(lbl);
          const acts = make('div', 'btn-row conflict-actions');
          const viewBtn = make('button', 'btn btn-xs', 'Inspect');
          viewBtn.type = 'button';
          viewBtn.addEventListener('click', () => openInlineDiff(`Conflict: ${c.path}`, c.conflict_marked || c.version_a || ''));
          const keepABtn = make('button', 'btn btn-xs', 'Keep A');
          keepABtn.type = 'button';
          keepABtn.title = `Keep ${c.agent_a_name || 'Agent A'} version`;
          keepABtn.addEventListener('click', () => handlers.onResolveConflict(c.path, 'keep_a', keepABtn));
          const keepBBtn = make('button', 'btn btn-xs', 'Keep B');
          keepBBtn.type = 'button';
          keepBBtn.title = `Keep ${c.agent_b_name || 'Agent B'} version`;
          keepBBtn.addEventListener('click', () => handlers.onResolveConflict(c.path, 'keep_b', keepBBtn));
          const askBtn = make('button', 'btn btn-xs', 'Ask Brain');
          askBtn.type = 'button';
          askBtn.addEventListener('click', () => handlers.onResolveConflict(c.path, 'brain', askBtn));
          acts.appendChild(viewBtn);
          acts.appendChild(keepABtn);
          acts.appendChild(keepBBtn);
          acts.appendChild(askBtn);
          item.appendChild(acts);
        }
        aPanel.appendChild(item);
      });

      resolvedConflicts.forEach((c) => {
        const item = make('div', 'attention-item');
        const lbl = make('span', 'attention-text mono', `Resolved ${c.path} (${c.resolution})`);
        item.appendChild(lbl);
        aPanel.appendChild(item);
      });

      container.appendChild(aPanel);
    }

    // 3. Per-agent table below Needs attention panel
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
      const vLabel = row.verify_status_label || (row.verify_passed ? 'PASS' : 'FAIL');
      const vKind = row.verify_passed ? 'pass' : (row.failure_kind === 'blocked_by_dependency' ? 'warn' : 'fail');
      const vChip = makeStatusChip(vKind, vLabel);
      if (row.verify_status_label) vChip.title = row.retry_feedback || row.verify_status_label;
      vTd.appendChild(vChip);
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

      if ((!row.verify_passed && row.failure_kind !== 'blocked_by_dependency') || (row.collision_files || []).length) {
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

    // 4. Inline diff drawer
    container.appendChild(inlineDiffBox);
  }

  function isSafeHref(rawUrl) {
    const clean = String(rawUrl || '').trim().replace(/[\u0000-\u0020]+/g, '');
    if (!clean) return '';
    if (/^https?:\/\//i.test(clean)) return clean;
    if (clean.startsWith('/') && !clean.startsWith('//') && !clean.includes(':')) return clean;
    return '';
  }

  function appendInlineMarkdown(parent, rawText) {
    const txt = String(rawText || '');
    // Safe inline tokenizer: backticks, **bold**, *italic* / _italic_, [label](url). Zero HTML parsing / innerHTML.
    const tokRe = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*|_[^_\n]+_|!\[[^\]]*\]\([^)]+\)|\[[^\]]+\]\([^)]+\))/g;
    let lastIdx = 0;
    let m;
    while ((m = tokRe.exec(txt)) !== null) {
      if (m.index > lastIdx) {
        parent.appendChild(document.createTextNode(txt.slice(lastIdx, m.index)));
      }
      const tok = m[0];
      if (tok.startsWith('`') && tok.endsWith('`')) {
        parent.appendChild(make('code', 'md-inline-code', tok.slice(1, -1)));
      } else if (tok.startsWith('**') && tok.endsWith('**')) {
        const strong = document.createElement('strong');
        appendInlineMarkdown(strong, tok.slice(2, -2));
        parent.appendChild(strong);
      } else if ((tok.startsWith('*') && tok.endsWith('*')) || (tok.startsWith('_') && tok.endsWith('_'))) {
        const em = document.createElement('em');
        em.textContent = tok.slice(1, -1);
        parent.appendChild(em);
      } else if (tok.startsWith('![')) {
        // Never render markdown images; render alt label as plain text
        parent.appendChild(document.createTextNode(tok));
      } else if (tok.startsWith('[')) {
        const lm = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(tok);
        const safeUrl = lm ? isSafeHref(lm[2]) : '';
        if (lm && safeUrl) {
          const a = document.createElement('a');
          a.href = safeUrl;
          a.target = '_blank';
          a.rel = 'noopener noreferrer';
          a.className = 'md-link';
          a.textContent = lm[1];
          parent.appendChild(a);
        } else {
          parent.appendChild(document.createTextNode(tok));
        }
      }
      lastIdx = tokRe.lastIndex;
    }
    if (lastIdx < txt.length) {
      parent.appendChild(document.createTextNode(txt.slice(lastIdx)));
    }
  }

  function appendMarkdownLines(root, textBlock) {
    const lines = String(textBlock || '').replace(/\r\n/g, '\n').split('\n');
    let listEl = null;
    let listTag = '';
    const flushList = () => {
      if (listEl) { root.appendChild(listEl); listEl = null; listTag = ''; }
    };
    lines.forEach((rawLine) => {
      const line = rawLine.replace(/\s+$/, '');
      if (!line.trim()) {
        flushList();
        return;
      }
      const hm = /^(#{1,4})\s+(.+)$/.exec(line);
      if (hm) {
        flushList();
        const lvl = Math.min(4, hm[1].length) + 1; // h2..h5
        const h = make(`h${lvl}`, 'md-heading');
        appendInlineMarkdown(h, hm[2]);
        root.appendChild(h);
        return;
      }
      const ulm = /^\s*[-*•]\s+(.+)$/.exec(line);
      if (ulm) {
        if (listTag !== 'ul') {
          flushList();
          listTag = 'ul';
          listEl = make('ul', 'md-list');
        }
        const li = document.createElement('li');
        appendInlineMarkdown(li, ulm[1]);
        listEl.appendChild(li);
        return;
      }
      const olm = /^\s*\d+\.\s+(.+)$/.exec(line);
      if (olm) {
        if (listTag !== 'ol') {
          flushList();
          listTag = 'ol';
          listEl = make('ol', 'md-list');
        }
        const li = document.createElement('li');
        appendInlineMarkdown(li, olm[1]);
        listEl.appendChild(li);
        return;
      }
      flushList();
      const p = make('p', 'md-para');
      appendInlineMarkdown(p, line);
      root.appendChild(p);
    });
    flushList();
  }

  function renderMarkdown(container, mdText) {
    clearEl(container);
    const wrap = make('div', 'md-prose');
    const raw = String(mdText || '').replace(/\r\n/g, '\n');
    if (!raw.trim()) {
      container.appendChild(wrap);
      return wrap;
    }
    const parts = raw.split(/```([^\n]*)\n([\s\S]*?)```/g);
    for (let i = 0; i < parts.length; i += 3) {
      if (parts[i]) appendMarkdownLines(wrap, parts[i]);
      if (i + 2 < parts.length) {
        const pre = make('pre', 'pre-block md-code-block');
        const code = make('code', '', parts[i + 2].replace(/\n$/, ''));
        if (parts[i + 1] && parts[i + 1].trim()) code.dataset.lang = parts[i + 1].trim();
        pre.appendChild(code);
        wrap.appendChild(pre);
      }
    }
    container.appendChild(wrap);
    return wrap;
  }

  return { make, clearEl, statusIcon, trashIcon, makeStatusChip, statusKind, shortModelName, shortPath, renderDiff, renderVerdict, renderMarkdown };
})();

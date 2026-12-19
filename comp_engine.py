"""Comparator, Split branch integrator, conflict resolver, Race ranker, and comp_report builder."""

import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

MAX_RACE_PATCH_BYTES = 2 * 1024 * 1024  # 2 MB cap per Race candidate output package

import apply_service
import plan_engine
import redact
import runner
import safety
import sandbox

_preserve_line_endings = apply_service.preserve_line_endings
detect_apply_conflicts = apply_service.detect_apply_conflicts
apply_files = apply_service.apply_files


def _redact(text: str) -> str:
    return redact.redact_secrets(text)


def _paths_overlap(a: str, b: str) -> bool:
    pa = Path(a).as_posix().removeprefix("./").rstrip("/")
    pb = Path(b).as_posix().removeprefix("./").rstrip("/")
    if not pa or not pb:
        return False
    return pa == pb or pa.startswith(f"{pb}/") or pb.startswith(f"{pa}/")


def find_scope_overlaps(rows: list[dict]) -> list[dict]:
    """Detect overlapping target_files among plan rows that are not ordered by depends_on."""
    by_id = {r.get("agent_id") or r.get("id"): r for r in rows if r.get("agent_id") or r.get("id")}

    def _ancestors(aid: str, seen: set[str] | None = None) -> set[str]:
        acc = set(seen or ())
        row = by_id.get(aid) or {}
        for dep in row.get("depends_on") or []:
            if dep not in acc:
                acc.add(dep)
                acc |= _ancestors(dep, acc)
        return acc

    overlaps: list[dict] = []
    for i in range(len(rows)):
        ra = rows[i]
        aid = ra.get("agent_id") or ra.get("id") or ""
        fa = [f for f in (ra.get("target_files") or []) if f]
        if not aid or not fa:
            continue
        anc_a = _ancestors(aid)
        for j in range(i + 1, len(rows)):
            rb = rows[j]
            bid = rb.get("agent_id") or rb.get("id") or ""
            fb = [f for f in (rb.get("target_files") or []) if f]
            if not bid or not fb:
                continue
            if bid in anc_a or aid in _ancestors(bid):
                continue
            shared = sorted({a for a in fa for b in fb if _paths_overlap(a, b)})
            if shared:
                overlaps.append({
                    "agent_a": aid,
                    "agent_a_title": ra.get("title") or aid,
                    "agent_b": bid,
                    "agent_b_title": rb.get("title") or bid,
                    "files": shared,
                })
    return overlaps


def _merge_3way_text(base_txt: str, a_txt: str, b_txt: str, label_a: str, label_b: str) -> tuple[bool, str]:
    """Simple line-level 3-way text merge fallback for non-git copy sandboxes."""
    if a_txt == b_txt:
        return True, a_txt
    if a_txt == base_txt:
        return True, b_txt
    if b_txt == base_txt:
        return True, a_txt

    base_lines = base_txt.splitlines(keepends=True)
    a_lines = a_txt.splitlines(keepends=True)
    b_lines = b_txt.splitlines(keepends=True)

    sm_a = difflib.SequenceMatcher(None, base_lines, a_lines)
    sm_b = difflib.SequenceMatcher(None, base_lines, b_lines)

    ops_a = [op for op in sm_a.get_opcodes() if op[0] != "equal"]
    ops_b = [op for op in sm_b.get_opcodes() if op[0] != "equal"]

    # Check if edit ranges in base overlap
    overlap = False
    for _, a1, a2, _, _ in ops_a:
        for _, b1, b2, _, _ in ops_b:
            if max(a1, b1) < min(a2, b2) or (a1 == a2 and b1 == b2 and a1 == b1):
                overlap = True
                break
        if overlap:
            break

    if overlap:
        marked = (
            f"<<<<<<< {label_a}\n{a_txt}"
            + ("" if a_txt.endswith("\n") or not a_txt else "\n")
            + "=======\n"
            + b_txt
            + ("" if b_txt.endswith("\n") or not b_txt else "\n")
            + f">>>>>>> {label_b}\n"
        )
        return False, marked

    # Non-overlapping hunks: apply sequentially from end to start on base_lines
    combined = list(base_lines)
    all_ops = [(a1, a2, a_lines[j1:j2]) for _, a1, a2, j1, j2 in ops_a] + [
        (b1, b2, b_lines[j1:j2]) for _, b1, b2, j1, j2 in ops_b
    ]
    for i1, i2, repl in sorted(all_ops, key=lambda x: (x[0], x[1]), reverse=True):
        combined[i1:i2] = repl
    return True, "".join(combined)


def _canonical_failure_kind(agent: dict) -> str:
    """Normalize agent failure into rate_limit|timeout|verify_failed|out_of_scope|other (or '' if clean)."""
    st = str(agent.get("status") or "").strip().lower()
    raw_fk = str(agent.get("failure_kind") or "").strip().lower()
    v_code = agent.get("verify_exit_code")
    oos = agent.get("out_of_scope_files") or []
    v_err = str(agent.get("verify_error") or "").lower()
    if raw_fk == "rate_limit" or "rate limit" in v_err or "429" in v_err:
        return "rate_limit"
    if raw_fk in ("timeout", "idle_timeout") or st == "timeout" or "timed out" in v_err or "idle timeout" in v_err:
        return "timeout"
    if st in ("fail", "error", "blocked", "stopped"):
        if raw_fk == "verify_failed" or (v_code not in (None, 0, -1)):
            return "verify_failed"
        return "verify_failed" if v_code == 1 else "other"
    if oos:
        return "out_of_scope"
    if v_code not in (None, 0):
        return "verify_failed"
    return ""


def _agent_feedback(agent: dict, conflicts_for_agent: list[str] | None = None) -> str:
    reasons: list[str] = []
    status = agent.get("status")
    v_code = agent.get("verify_exit_code")
    v_err = (agent.get("verify_error") or "").strip()
    oos = agent.get("out_of_scope_files") or []
    fk = _canonical_failure_kind(agent)
    if status in ("fail", "error", "timeout", "stopped", "blocked"):
        tail = v_err.splitlines()[-1] if v_err else ""
        if fk == "rate_limit":
            reasons.append(tail or "Provider rate limit hit")
        elif fk == "timeout":
            reasons.append(tail or "Worker timed out")
        elif fk == "verify_failed" and v_code not in (None, 0):
            reasons.append(f"Verify exited {v_code}: {tail or 'check verify log'}")
        elif tail:
            reasons.append(tail)
        else:
            reasons.append(f"Worker ended with status={status}")
    if oos:
        reasons.append(f"Touched out-of-scope files: {', '.join(oos[:5])}")
    if conflicts_for_agent:
        reasons.append(f"Merge conflict on {', '.join(conflicts_for_agent[:4])}")
    return " | ".join(reasons)


def _run_verify_commands(
    work_dir: Path,
    verify_cmds: list[str],
    approved_cmds: list[str] | set[str] | None = None,
    log_root: Path | None = None,
    run_id: str = "",
) -> tuple[bool, int, str]:
    cmds: list[str] = []
    for raw in verify_cmds:
        for single in safety.split_verify_lines(raw):
            if single not in cmds:
                cmds.append(single)
    if not cmds:
        return True, 0, "No verify command configured."
    cfg = runner.load_config()
    extra_allow = cfg.get("verify_allowlist")
    child_env = safety.restricted_verify_env(cfg)
    logs: list[str] = []
    for cmd in cmds:
        v_code, v_out = safety.run_safe_verify(
            cmd,
            work_dir,
            approved_cmds=approved_cmds,
            extra_allowlist=extra_allow,
            timeout=60,
            env=child_env,
            log_root=log_root,
            agent_id="integration",
            run_id=run_id,
        )
        logs.append(f"$ {cmd} (exit={v_code})\n{v_out or 'OK'}")
        if v_code != 0:
            return False, v_code, "\n\n".join(logs)
    return True, 0, "\n\n".join(logs)


def _matching_passing_deps(agent: dict, passing: list[dict], refs: list[dict]) -> list[dict]:
    """Identify which passing agent(s) supply files/modules required by `agent`."""
    pass_by_id = {p["id"]: p for p in passing}
    chosen: list[dict] = []
    seen: set[str] = set()

    def _add(p: dict | None) -> None:
        if p and p["id"] not in seen:
            seen.add(p["id"])
            chosen.append(p)

    for did in agent.get("depends_on") or []:
        _add(pass_by_id.get(did))
    for rf in refs:
        _add(pass_by_id.get(rf.get("dep_id") or ""))

    snaps = agent.get("snapshots") or {}
    snap_mods: set[str] = set()
    snap_blob = "\n".join(v for v in snaps.values() if isinstance(v, str))
    for m in re.finditer(r"(?:from|import)\s+([A-Za-z_][\w.]*)", snap_blob):
        snap_mods.add(m.group(1))
        snap_mods.add(m.group(1).split(".", 1)[0])
    err_txt = str(agent.get("verify_error") or "")

    for p in passing:
        for ch_file in p.get("files_changed") or []:
            nf = ch_file.replace("\\", "/").strip("./")
            bn = nf.rsplit("/", 1)[-1]
            stem = bn[:-3] if bn.endswith(".py") else bn
            if (nf and (nf in err_txt or nf in snap_blob)) or (bn and (bn in err_txt or bn in snap_blob)) or (stem and stem in snap_mods):
                _add(p)
                break
    if not chosen:
        for p in passing:
            if p.get("files_changed"):
                _add(p)
    if not chosen and passing:
        _add(passing[0])
    return chosen


def integrate_split(
    cwd: str,
    run_id: str,
    agents: list[dict],
    base_commit: str = "",
    repo_root: Path | None = None,
    base_manifest: dict[str, bytes] | None = None,
    approved_verify_cmds: list[str] | set[str] | None = None,
) -> dict:
    """Merge Split-mode agent branches/patches in DAG order, re-verify non-isolated checks, and attribute failures."""
    ws = Path(cwd).resolve()
    raw_active = [a for a in agents if a.get("assigned") or a.get("status") not in ("idle", None)]
    active = plan_engine.topo_order_items(raw_active)
    passing = [a for a in active if a.get("status") == "pass"]
    verify_candidates = [
        a for a in active
        if a.get("status") == "fail"
        and _canonical_failure_kind(a) == "verify_failed"
        and str(a.get("verify_cmd") or "").strip()
        and (a.get("branch") or a.get("snapshots"))
    ]

    conflicts: list[dict] = []
    conflicted_paths: set[str] = set()
    staged: list[dict] = []
    integrated_diff = ""
    verify_logs: list[str] = []
    int_verify_ok = True
    int_verify_code: int | None = 0
    dep_resolved: dict[str, dict] = {}
    integrated_agents: list[dict] = list(passing)

    for a in active:
        v_head = f"[{a['name']}] status={a.get('status')} verify_cmd={a.get('verify_cmd') or 'none'} exit={a.get('verify_exit_code')}"
        verify_logs.append(f"{v_head}\n{a.get('verify_error') or 'OK'}" if a.get("verify_error") else v_head)

    if passing or verify_candidates:
        int_sb = sandbox.Sandbox.create(ws, run_id, "int", base_commit=base_commit, repo_root=repo_root)
        try:
            git_bin = shutil.which("git")
            file_owner: dict[str, tuple[str, str]] = {}
            is_git_int = int_sb.kind == "git" and int_sb.repo_root and git_bin

            def _git_merge_agent(ag: dict, *, record_conflicts: bool = True) -> bool:
                br = ag.get("branch") or ""
                if not br or not (ag.get("files_changed") or []):
                    return True
                mres = sandbox._git(git_bin, ["merge", "--no-commit", "--no-ff", br], int_sb.worktree_root)
                if mres.returncode == 0:
                    st = sandbox._git(git_bin, ["status", "--porcelain"], int_sb.worktree_root)
                    if st.stdout.strip():
                        sandbox._git(
                            git_bin,
                            ["-c", "user.name=agent-orch", "-c", "user.email=orch@local", "commit", "-m", f"merge-{ag['id']}", "--no-edit"],
                            int_sb.worktree_root,
                        )
                    for f in ag.get("files_changed") or []:
                        file_owner[f] = (ag["id"], ag["name"])
                    return True
                if record_conflicts:
                    unmerged = sandbox._git(git_bin, ["diff", "--name-only", "--diff-filter=U"], int_sb.worktree_root).stdout.splitlines()
                    rel_sub = int_sb.agent_cwd.relative_to(int_sb.worktree_root) if int_sb.agent_cwd != int_sb.worktree_root else Path()
                    prefix = f"{rel_sub.as_posix()}/" if str(rel_sub) != "." else ""
                    for raw_p in unmerged:
                        raw_p = raw_p.strip()
                        if not raw_p:
                            continue
                        rel = Path(raw_p).as_posix().removeprefix(prefix)
                        base_txt = sandbox._git(git_bin, ["show", f":1:{raw_p}"], int_sb.worktree_root).stdout
                        ours_txt = sandbox._git(git_bin, ["show", f":2:{raw_p}"], int_sb.worktree_root).stdout
                        theirs_txt = sandbox._git(git_bin, ["show", f":3:{raw_p}"], int_sb.worktree_root).stdout
                        fp = int_sb.worktree_root / raw_p
                        marked_txt = fp.read_text(encoding="utf-8", errors="replace") if fp.is_file() else ""
                        prev_id, prev_name = file_owner.get(rel, ("previous", "Previous Agent"))
                        conflicted_paths.add(rel)
                        conflicts.append({
                            "path": rel,
                            "agent_a": prev_id,
                            "agent_a_name": prev_name,
                            "agent_b": ag["id"],
                            "agent_b_name": ag["name"],
                            "base": base_txt,
                            "version_a": ours_txt,
                            "version_b": theirs_txt,
                            "conflict_marked": marked_txt,
                            "resolution": None,
                            "resolved_content": None,
                        })
                sandbox._git(git_bin, ["merge", "--abort"], int_sb.worktree_root)
                return False

            base_map = {} if is_git_int else {k: v.decode("utf-8", errors="replace") for k, v in (base_manifest or int_sb.base_manifest).items()}
            current_map = dict(base_map)

            def _copy_merge_agent(ag: dict, *, record_conflicts: bool = True) -> bool:
                snaps = ag.get("snapshots") or {}
                for rel, new_txt in snaps.items():
                    base_txt = base_map.get(rel, "")
                    cur_txt = current_map.get(rel, "")
                    if new_txt is None:
                        current_map.pop(rel, None)
                        fp = (int_sb.agent_cwd / rel).resolve()
                        if fp.is_file():
                            fp.unlink()
                        file_owner[rel] = (ag["id"], ag["name"])
                        continue
                    if rel not in file_owner:
                        current_map[rel] = new_txt
                        fp = (int_sb.agent_cwd / rel).resolve()
                        fp.parent.mkdir(parents=True, exist_ok=True)
                        fp.write_text(new_txt, encoding="utf-8")
                        file_owner[rel] = (ag["id"], ag["name"])
                    else:
                        prev_id, prev_name = file_owner[rel]
                        ok, merged_txt = _merge_3way_text(base_txt, cur_txt, new_txt, prev_name, ag["name"])
                        if ok:
                            current_map[rel] = merged_txt
                            fp = (int_sb.agent_cwd / rel).resolve()
                            fp.parent.mkdir(parents=True, exist_ok=True)
                            fp.write_text(merged_txt, encoding="utf-8")
                        else:
                            if not record_conflicts:
                                return False
                            conflicted_paths.add(rel)
                            conflicts.append({
                                "path": rel,
                                "agent_a": prev_id,
                                "agent_a_name": prev_name,
                                "agent_b": ag["id"],
                                "agent_b_name": ag["name"],
                                "base": base_txt,
                                "version_a": cur_txt,
                                "version_b": new_txt,
                                "conflict_marked": merged_txt,
                                "resolution": None,
                                "resolved_content": None,
                            })
                            return False
                return True

            for a in passing:
                if is_git_int:
                    _git_merge_agent(a, record_conflicts=True)
                else:
                    _copy_merge_agent(a, record_conflicts=True)

            # Re-verify agents whose isolated verify failed only due to missing dependency edits
            if not conflicts and verify_candidates and passing:
                for a in verify_candidates:
                    other_rows = [o for o in active if o["id"] != a["id"]]
                    iso, refs = plan_engine.is_isolated_verify(
                        a.get("verify_cmd") or "",
                        a.get("target_files") or a.get("files_changed") or [],
                        other_rows,
                        cwd=int_sb.agent_cwd,
                    )
                    deps_hit = _matching_passing_deps(a, passing, refs)
                    if not (not iso or deps_hit):
                        continue
                    if is_git_int:
                        pre_head = sandbox._git(git_bin, ["rev-parse", "HEAD"], int_sb.worktree_root).stdout.strip()
                        saved_owners = dict(file_owner)
                        merged_ok = _git_merge_agent(a, record_conflicts=False)
                        if not merged_ok:
                            continue
                        v_ok, v_code, v_log = _run_verify_commands(
                            int_sb.agent_cwd, [a.get("verify_cmd") or ""], approved_cmds=approved_verify_cmds, log_root=ws, run_id=run_id
                        )
                        if v_ok:
                            dep_names = [d["name"] for d in deps_hit]
                            dep_resolved[a["id"]] = {"dep_names": dep_names, "dep_ids": [d["id"] for d in deps_hit], "log": v_log}
                            integrated_agents.append(a)
                            verify_logs.append(f"[{a['name']} -> Integrated Re-Verify (depends on {', '.join(dep_names)})]\n{v_log}")
                        else:
                            if pre_head:
                                sandbox._git(git_bin, ["reset", "--hard", pre_head], int_sb.worktree_root)
                                sandbox._git(git_bin, ["clean", "-fd"], int_sb.worktree_root)
                            file_owner.clear()
                            file_owner.update(saved_owners)
                            verify_logs.append(f"[{a['name']} -> Integrated Re-Verify FAILED (exit={v_code})]\n{v_log}")
                    else:
                        saved_map = dict(current_map)
                        saved_owners = dict(file_owner)
                        merged_ok = _copy_merge_agent(a, record_conflicts=False)
                        if merged_ok:
                            v_ok, v_code, v_log = _run_verify_commands(
                                int_sb.agent_cwd, [a.get("verify_cmd") or ""], approved_cmds=approved_verify_cmds, log_root=ws, run_id=run_id
                            )
                        else:
                            v_ok, v_code, v_log = False, 1, "Merge conflict during tentative integration."
                        if v_ok:
                            dep_names = [d["name"] for d in deps_hit]
                            dep_resolved[a["id"]] = {"dep_names": dep_names, "dep_ids": [d["id"] for d in deps_hit], "log": v_log}
                            integrated_agents.append(a)
                            verify_logs.append(f"[{a['name']} -> Integrated Re-Verify (depends on {', '.join(dep_names)})]\n{v_log}")
                        else:
                            for rel in set(current_map) | set(saved_map):
                                fp = (int_sb.agent_cwd / rel).resolve()
                                if rel in saved_map:
                                    fp.parent.mkdir(parents=True, exist_ok=True)
                                    fp.write_text(saved_map[rel], encoding="utf-8")
                                elif fp.is_file():
                                    fp.unlink()
                            current_map.clear()
                            current_map.update(saved_map)
                            file_owner.clear()
                            file_owner.update(saved_owners)
                            verify_logs.append(f"[{a['name']} -> Integrated Re-Verify FAILED (exit={v_code})]\n{v_log}")

            if is_git_int:
                # Finalize integration diff + staged files (excluding conflicted paths)
                int_sb.finalize(max_diff=24000)
                names_res = sandbox._git(git_bin, ["diff", "--name-status", int_sb.base_commit, int_sb.head_commit], int_sb.worktree_root)
                rel_sub = int_sb.agent_cwd.relative_to(int_sb.worktree_root) if int_sb.agent_cwd != int_sb.worktree_root else Path()
                prefix = f"{rel_sub.as_posix()}/" if str(rel_sub) != "." else ""
                changed_int: list[str] = []
                for line in names_res.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) < 2:
                        continue
                    code, raw_p = parts[0], parts[-1]
                    rel = Path(raw_p).as_posix().removeprefix(prefix)
                    if any(rel == s or rel.startswith(f"{s}/") for s in sandbox.SKIP_COPY) or ".egg-info/" in rel or safety.is_opencode_injected_path(int_sb.agent_cwd / rel):
                        continue
                    if rel in conflicted_paths:
                        continue
                    changed_int.append(rel)
                    fp = (int_sb.agent_cwd / rel).resolve()
                    if code.startswith("D"):
                        staged.append({"path": rel, "content": "", "deleted": True, "size": 0})
                    elif fp.is_file() and fp.stat().st_size <= 262144:
                        txt = fp.read_text(encoding="utf-8", errors="replace")
                        staged.append({"path": rel, "content": txt, "deleted": False, "size": len(txt.encode("utf-8"))})
                if changed_int:
                    integrated_diff = sandbox._git(git_bin, ["diff", int_sb.base_commit, int_sb.head_commit, "--", *changed_int], int_sb.agent_cwd).stdout[:24000]
            else:
                metrics = int_sb.finalize(max_diff=24000)
                integrated_diff = metrics.get("diff_preview") or ""
                for rel, val in (metrics.get("snapshots") or {}).items():
                    if rel in conflicted_paths or safety.is_opencode_injected_path(int_sb.agent_cwd / rel):
                        continue
                    if val is None:
                        staged.append({"path": rel, "content": "", "deleted": True, "size": 0})
                    else:
                        staged.append({"path": rel, "content": val, "deleted": False, "size": len(val.encode("utf-8"))})

            if conflicts:
                int_verify_ok = False
                int_verify_code = None
                verify_logs.append(f"[Integration Verify] Skipped until {len(conflicts)} merge conflict(s) are resolved.")
            elif integrated_agents:
                v_cmds: list[str] = []
                for ag in integrated_agents:
                    v_cmd = ag.get("verify_cmd") or ""
                    other_rows = [o for o in active if o["id"] != ag["id"]]
                    iso, _ = plan_engine.is_isolated_verify(v_cmd, ag.get("target_files") or ag.get("files_changed") or [], other_rows, cwd=int_sb.agent_cwd)
                    if not iso or v_cmd:
                        v_cmds.append(v_cmd)
                int_verify_ok, int_verify_code, int_vlog = _run_verify_commands(
                    int_sb.agent_cwd, v_cmds, approved_cmds=approved_verify_cmds, log_root=ws, run_id=run_id
                )
                verify_logs.append(f"[Integration Verify]\n{int_vlog}")
        finally:
            int_sb.cleanup(delete_branch=True)

    sandbox.cleanup_run(ws, run_id)
    return _build_split_result(active, conflicts, staged, integrated_diff, verify_logs, int_verify_ok, int_verify_code, dep_resolved=dep_resolved)


def _build_split_result(
    active: list[dict],
    conflicts: list[dict],
    staged: list[dict],
    integrated_diff: str,
    verify_logs: list[str],
    int_verify_ok: bool,
    int_verify_code: int | None,
    dep_resolved: dict[str, dict] | None = None,
) -> dict:
    conflict_by_agent: dict[str, list[str]] = {}
    for c in conflicts:
        if c.get("resolution") is None:
            conflict_by_agent.setdefault(c["agent_a"], []).append(c["path"])
            conflict_by_agent.setdefault(c["agent_b"], []).append(c["path"])

    by_id = {a["id"]: a for a in active if a.get("id")}
    dep_resolved = dep_resolved or {}

    def _blocked_root_names(ag: dict) -> tuple[list[str], list[str]]:
        seen: set[str] = set()
        roots: list[str] = []
        queue = list(ag.get("blocked_by") or ag.get("depends_on") or [])
        while queue:
            did = queue.pop(0)
            if did in seen or did not in by_id:
                continue
            seen.add(did)
            up = by_id[did]
            if up.get("status") == "blocked":
                queue.extend(up.get("blocked_by") or up.get("depends_on") or [])
            elif up.get("status") not in (None, "pass"):
                roots.append(did)
        return roots, [by_id[r]["name"] for r in roots if r in by_id]

    rows: list[dict] = []
    failing: list[dict] = []
    all_files: dict[str, dict] = {}
    diff_chunks: list[str] = []

    for a in active:
        st = a.get("status") or "idle"
        v_code = a.get("verify_exit_code")
        res_info = dep_resolved.get(a["id"])
        ag_conflicts = conflict_by_agent.get(a["id"], [])
        verify_status_label = ""
        dep_agent_name = ""
        if res_info:
            v_ok = True
            v_code = 0
            st = "pass"
            fk_row = ""
            dep_names = list(res_info.get("dep_names") or [])
            dep_agent_name = dep_names[0] if dep_names else ""
            verify_status_label = f"depends on {', '.join(dep_names)}" if dep_names else "PASS (integrated)"
            fb = ""
        elif st == "blocked":
            v_ok = False
            roots, root_names = _blocked_root_names(a)
            dep_agent_name = root_names[0] if root_names else ""
            verify_status_label = f"depends on {', '.join(root_names)}" if root_names else "depends on upstream"
            fk_row = "blocked_by_dependency"
            fb = f"Blocked: {verify_status_label}"
        else:
            v_ok = st == "pass" and (v_code in (None, 0))
            fk_row = _canonical_failure_kind(a)
            fb = _agent_feedback(a, ag_conflicts)
            if not v_ok:
                failing.append({"agent_id": a["id"], "name": a["name"], "reason": fb or f"status {st}"})
        added = a.get("lines_added")
        removed = a.get("lines_deleted")
        if added is None or removed is None:
            added, removed = sandbox.count_diff_lines(a.get("diff") or "")
        rows.append({
            "agent_id": a["id"],
            "name": a["name"],
            "model_used": a.get("model_used") or a.get("model") or "",
            "status": st,
            "failure_kind": fk_row,
            "depends_on_agent": dep_agent_name,
            "verify_status_label": verify_status_label,
            "attempts": max(1 if st != "idle" else 0, int(a.get("attempt") or len(a.get("attempt_history") or []) or 0)),
            "partial_files": list((a.get("partial_work") or {}).get("files") or [])[:8],
            "duration_sec": a.get("duration_sec") or 0.0,
            "files": a.get("files_changed") or [],
            "out_of_scope": a.get("out_of_scope_files") or [],
            "verify_passed": v_ok,
            "verify_exit_code": v_code,
            "lines_added": added,
            "lines_deleted": removed,
            "diff": a.get("diff") or "",
            "collision_files": ag_conflicts,
            "retry_feedback": fb,
        })
        for f in a.get("files_changed") or []:
            entry = all_files.setdefault(f, {"path": f, "agents": [], "collision": False})
            entry["agents"].append(a["name"])
            entry["collision"] = f in conflict_by_agent.get(a["id"], [])
        if a.get("diff"):
            diff_chunks.append(f"=== {a['name']} ({a.get('model_used') or a.get('model')}) ===\n{a['diff']}")

    unresolved = [c for c in conflicts if c.get("resolution") is None]
    unresolved_paths = {c.get("path") for c in unresolved if c.get("path")}
    clean_staged = [dict(s, verified=bool(int_verify_ok and not unresolved)) for s in staged if s.get("path") not in unresolved_paths]
    staged_verified = bool(int_verify_ok and not unresolved)
    any_oos = any(r["out_of_scope"] for r in rows)
    if not active or failing or (not unresolved and not int_verify_ok):
        overall = safety.CompOverall.FAIL
    elif unresolved or any_oos:
        overall = safety.CompOverall.NEEDS_ATTENTION
    else:
        overall = safety.CompOverall.PASS

    if overall == safety.CompOverall.PASS:
        summary = f"All {len(rows)} agent(s) merged cleanly and passed verification."
    elif unresolved:
        summary = f"{len(unresolved)} merge conflict(s) require resolution before applying."
    elif failing:
        summary = f"{len(failing)} failing agent(s); inspect verdict or retry."
    elif not int_verify_ok:
        summary = f"Integrated verification failed (exit {int_verify_code})."
    else:
        summary = f"{len(failing)} failing agent(s); inspect verdict or retry."

    for ent in all_files.values():
        ent["merged"] = ent["path"] not in unresolved_paths and not ent["collision"]

    combined_diff = _redact(integrated_diff or "\n\n".join(diff_chunks))
    collisions_map = {c["path"]: [c["agent_a_name"], c["agent_b_name"]] for c in unresolved}
    return redact.redact_obj({
        "mode": "split",
        "overall": overall,
        "summary": summary,
        "rows": rows,
        "file_table": sorted(all_files.values(), key=lambda x: x["path"]),
        "merged_files": [s["path"] for s in clean_staged if s.get("path")],
        "staged_unverified": not staged_verified,
        "collisions": collisions_map,
        "conflicts": conflicts,
        "failing_agents": failing,
        "diff": combined_diff,
        "integrated_verify_passed": int_verify_ok,
        "integrated_verify_code": int_verify_code,
        "verify_log": "\n\n".join(verify_logs),
    }) | {"staged_files": clean_staged}


def resolve_and_reverify_split(
    cwd: str,
    run_id: str,
    comp_result: dict,
    agents: list[dict],
    conflict_path: str,
    choice: str,
    resolved_content: str,
    base_commit: str = "",
    repo_root: Path | None = None,
    approved_verify_cmds: list[str] | set[str] | None = None,
) -> dict:
    """Apply a conflict resolution to staged integration files and re-run integrated verify once all resolve."""
    conflicts = [dict(c) for c in (comp_result.get("conflicts") or [])]
    target = next((c for c in conflicts if c.get("path") == conflict_path), None)
    if not target:
        raise ValueError(f"Conflict not found for {conflict_path}")
    target["resolution"] = choice
    target["resolved_content"] = resolved_content

    staged = [dict(s) for s in (comp_result.get("staged_files") or [])]
    found_staged = next((s for s in staged if s.get("path") == conflict_path), None)
    if found_staged:
        found_staged["content"] = resolved_content
        found_staged["deleted"] = False
        found_staged["size"] = len(resolved_content.encode("utf-8"))
    else:
        staged.append({"path": conflict_path, "content": resolved_content, "deleted": False, "size": len(resolved_content.encode("utf-8"))})

    unresolved = [c for c in conflicts if c.get("resolution") is None]
    active = [a for a in agents if a.get("assigned") or a.get("status") not in ("idle", None)]
    verify_logs = [f"[{a['name']}] status={a.get('status')} exit={a.get('verify_exit_code')}" for a in active]

    int_verify_ok = False
    int_verify_code: int | None = None
    integrated_diff = comp_result.get("diff") or ""

    if not unresolved:
        ws = Path(cwd).resolve()
        sb = sandbox.Sandbox.create(ws, run_id, "verify_res", base_commit=base_commit, repo_root=repo_root)
        try:
            apply_files(sb.agent_cwd, staged)
            metrics = sb.finalize(max_diff=24000)
            integrated_diff = metrics.get("diff_preview") or integrated_diff
            v_cmds = [a.get("verify_cmd") or "" for a in active if a.get("status") == "pass"]
            int_verify_ok, int_verify_code, int_vlog = _run_verify_commands(
                sb.agent_cwd, v_cmds, approved_cmds=approved_verify_cmds, log_root=ws, run_id=run_id
            )
            verify_logs.append(f"[Integration Verify after resolution]\n{int_vlog}")
        finally:
            sb.cleanup(delete_branch=True)
            sandbox.cleanup_run(ws, run_id)
    else:
        verify_logs.append(f"[Integration Verify] Waiting on {len(unresolved)} remaining conflict(s).")

    return _build_split_result(active, conflicts, staged, integrated_diff, verify_logs, int_verify_ok, int_verify_code)


def persist_race_outputs(
    ws: Path,
    run_id: str,
    agent_id: str,
    workdir: Path,
    changed: list[str],
    deleted: list[str],
    max_total_bytes: int = MAX_RACE_PATCH_BYTES,
) -> dict:
    """Persist Race candidate outputs into .orch/outputs/<run_id>/<agent_id>/ before worktree cleanup."""
    if not Path(ws).is_dir():
        return {"error": "workspace missing", "staged": []}
    out_root = Path(ws).resolve() / ".orch" / "outputs" / run_id / agent_id
    files_dir = out_root / "files"
    if out_root.exists():
        shutil.rmtree(out_root, ignore_errors=True)
    out_root.mkdir(parents=True, exist_ok=True)
    work_root = Path(workdir).resolve()
    del_set = {Path(d).as_posix().lstrip("/") for d in (deleted or [])}
    kept_files: list[str] = []
    total_bytes = 0
    exceeded_cap = False
    error_msg = ""

    for rel in changed or []:
        norm = Path(str(rel)).as_posix().lstrip("/")
        if not norm or norm.startswith("..") or norm in del_set:
            continue
        sp = (work_root / norm).resolve()
        if not sp.is_relative_to(work_root) or not sp.is_file():
            continue
        sz = sp.stat().st_size
        total_bytes += sz
        if total_bytes > max_total_bytes:
            exceeded_cap = True
            error_msg = f"Race candidate output exceeds size cap ({total_bytes} > {max_total_bytes} bytes)."
            if files_dir.exists():
                shutil.rmtree(files_dir, ignore_errors=True)
            break
        dp = (files_dir / norm).resolve()
        if not dp.is_relative_to(files_dir.resolve()):
            continue
        dp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sp, dp)
        kept_files.append(norm)

    manifest = {
        "agent_id": agent_id,
        "run_id": run_id,
        "files": kept_files,
        "deleted": sorted(del_set),
        "total_bytes": total_bytes,
        "max_bytes": int(max_total_bytes),
        "exceeded_cap": exceeded_cap,
        "error": error_msg,
    }
    (out_root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def load_race_staged(ws: str | Path, run_id: str, agent_id: str) -> tuple[list[dict], str]:
    """Load persisted Race candidate staged files from .orch/outputs/<run_id>/<agent_id>/."""
    if not run_id or not agent_id:
        return [], ""
    out_root = Path(ws).resolve() / ".orch" / "outputs" / run_id / agent_id
    mp = out_root / "manifest.json"
    if not mp.is_file():
        return [], ""
    try:
        manifest = json.loads(mp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], ""
    if manifest.get("exceeded_cap"):
        return [], str(manifest.get("error") or "Race candidate output exceeds size cap")
    files_root = (out_root / "files").resolve()
    staged: list[dict] = []
    for rel in manifest.get("files") or []:
        norm = Path(str(rel)).as_posix().lstrip("/")
        fp = (files_root / norm).resolve()
        if not fp.is_relative_to(files_root) or not fp.is_file():
            continue
        sz = fp.stat().st_size
        preview_txt = fp.read_text(encoding="utf-8", errors="replace") if sz <= 262144 else ""
        staged.append({"path": norm, "src_path": str(fp), "content": preview_txt, "deleted": False, "size": sz, "verified": True})
    for rel in manifest.get("deleted") or []:
        staged.append({"path": rel, "content": "", "deleted": True, "size": 0, "verified": True})
    return staged, ""


def prepare_race_workdir(cwd: Path, run_id: str, agent_id: str) -> Path:
    """Create an isolated sandbox workspace for Race mode (delegates to unified Sandbox)."""
    sb = sandbox.Sandbox.create(cwd, run_id, agent_id)
    return sb.agent_cwd


def collect_staged_files(workdir: Path, rel_paths: list[str]) -> list[dict]:
    """Read modified/created files inside workdir safely for staged Workspace Apply."""
    staged: list[dict] = []
    root = workdir.resolve()
    for rel in rel_paths:
        clean_rel = Path(rel).as_posix().lstrip("/")
        if clean_rel.startswith(".."):
            continue
        fp = (root / clean_rel).resolve()
        if not fp.is_relative_to(root) or not fp.is_file() or fp.stat().st_size > 262144:
            continue
        try:
            staged.append({"path": clean_rel, "content": fp.read_text(encoding="utf-8", errors="replace"), "deleted": False, "size": fp.stat().st_size})
        except OSError:
            continue
    return staged


def compare_race(cwd: str, agents: list[dict], winner_id: str | None = None, run_id: str = "") -> dict:
    """Rank competing Race-mode models on verify pass, scope cleanliness, diff, and speed."""
    active = [a for a in agents if a.get("assigned") or a.get("status") not in ("idle", None)]
    scored: list[dict] = []
    diff_chunks: list[str] = []
    verify_chunks: list[str] = []

    for a in active:
        st = a.get("status") or "idle"
        v_code = a.get("verify_exit_code")
        v_ok = st == "pass" and (v_code in (None, 0))
        files = a.get("files_changed") or []
        oos = a.get("out_of_scope_files") or []
        diff_txt = a.get("diff") or ""
        added, removed = sandbox.count_diff_lines(diff_txt)
        diff_lines = added + removed or len(diff_txt.splitlines())
        dur = float(a.get("duration_sec") or 0.0)
        score = (100.0 if v_ok else 0.0) - (15.0 * len(oos)) + (5.0 if files else -10.0) + max(0.0, 10.0 - dur / 5.0)
        notes = [
            "verify pass" if v_ok else f"fail (exit={v_code})",
            f"{len(files)} file(s), +{added}/-{removed} lines",
        ]
        if oos:
            notes.append(f"{len(oos)} out-of-scope")
        scored.append({
            "agent_id": a["id"],
            "name": a["name"],
            "model_used": a.get("model_used") or a.get("model") or "",
            "status": st,
            "failure_kind": _canonical_failure_kind(a),
            "attempts": max(1 if st != "idle" else 0, int(a.get("attempt") or len(a.get("attempt_history") or []) or 0)),
            "partial_files": list((a.get("partial_work") or {}).get("files") or [])[:8],
            "duration_sec": round(dur, 2),
            "verify_passed": v_ok,
            "verify_exit_code": v_code,
            "files": files,
            "lines_added": added,
            "lines_deleted": removed,
            "diff_lines": diff_lines,
            "diff": diff_txt,
            "score": round(score, 1),
            "notes": "; ".join(notes),
            "retry_feedback": _agent_feedback(a),
            "race_workdir": a.get("race_workdir") or "",
            "snapshots": a.get("snapshots") or {},
        })
        if diff_txt:
            diff_chunks.append(f"=== {a['name']} [{a.get('model_used') or ''}] ===\n{diff_txt}")
        verify_chunks.append(f"[{a['name']} | {a.get('model_used')}] status={st} exit={v_code}\n{a.get('verify_error') or 'OK'}")

    scored.sort(key=lambda r: (r["score"], -r["duration_sec"]), reverse=True)
    for idx, r in enumerate(scored):
        r["rank"] = idx + 1

    chosen_id = winner_id or (scored[0]["agent_id"] if scored else None)
    winner = next((r for r in scored if r["agent_id"] == chosen_id), scored[0] if scored else None)
    staged: list[dict] = []
    staged_error = ""
    if winner:
        persisted_staged, p_err = load_race_staged(cwd, run_id, winner["agent_id"]) if run_id else ([], "")
        if p_err:
            staged_error = p_err
        elif persisted_staged:
            staged = persisted_staged
        else:
            snaps = winner.get("snapshots") or {}
            if snaps:
                for rel, val in snaps.items():
                    if val is None:
                        staged.append({"path": rel, "content": "", "deleted": True, "size": 0})
                    else:
                        staged.append({"path": rel, "content": val, "deleted": False, "size": len(val.encode("utf-8"))})
            elif winner.get("race_workdir") and Path(winner["race_workdir"]).is_dir():
                staged = collect_staged_files(Path(winner["race_workdir"]), winner.get("files") or [])

    any_pass = any(r["verify_passed"] for r in scored)
    overall = safety.CompOverall.PASS if any_pass else safety.CompOverall.FAIL
    top_one = scored[0] if scored else None
    why_top = (
        f"Why #1 ({top_one['name']}): {'passed verification' if top_one['verify_passed'] else 'failed verification'}, "
        f"{top_one['duration_sec']}s, +{top_one['lines_added']}/-{top_one['lines_deleted']} diff lines"
        if top_one
        else ""
    )
    summary = (
        (
            f"User selected: {winner['name']} ({winner['model_used']}, rank #{winner['rank']}, score {winner['score']})."
            if winner_id
            else f"Winner: {winner['name']} ({winner['model_used']}) ranked #1 with score {winner['score']}."
        )
        if winner
        else "No race candidates ran."
    )
    failing = [{"agent_id": r["agent_id"], "name": r["name"], "reason": r["notes"]} for r in scored if not r["verify_passed"]]
    return redact.redact_obj({
        "mode": "race",
        "overall": overall,
        "summary": summary,
        "why_top": why_top,
        "winner_id": winner["agent_id"] if winner else None,
        "selected_by_user": bool(winner_id and winner),
        "staged_unverified": not (winner["verify_passed"] if winner else False),
        "staged_error": staged_error,
        "candidates": [{k: v for k, v in c.items() if k != "snapshots"} for c in scored],
        "failing_agents": failing,
        "diff": "\n\n".join(diff_chunks),
        "verify_log": "\n\n".join(verify_chunks),
    }) | {"staged_files": staged}


def build_comp_report(
    comp_result: dict,
    agents: list[dict],
    prompt: str,
    max_chars: int = 3200,
    acceptance_criteria: list[str] | None = None,
) -> dict:
    """Build a compact, size-capped, secret-redacted comp_report for Brain review."""
    mode = comp_result.get("mode", "split")
    overall = safety.normalize_comp_overall(comp_result.get("overall"), default=safety.CompOverall.FAIL)
    risks: list[str] = []
    conflicts = [
        {"path": c.get("path"), "agents": [c.get("agent_a_name"), c.get("agent_b_name")], "resolved": c.get("resolution") is not None}
        for c in (comp_result.get("conflicts") or [])
    ]
    unresolved_count = sum(1 for c in conflicts if not c["resolved"])
    if unresolved_count:
        risks.append(f"{unresolved_count} unresolved merge conflict(s)")

    candidates = []
    if mode == "race":
        for c in comp_result.get("candidates") or []:
            fk = str(c.get("failure_kind") or "")
            if not c.get("verify_passed"):
                if fk == "rate_limit":
                    risks.append(f"{c['name']} hit rate limit (infra failure)")
                elif fk == "timeout":
                    risks.append(f"{c['name']} timed out (infra failure)")
                elif fk == "verify_failed":
                    risks.append(f"{c['name']} failed verification")
                else:
                    risks.append(f"{c['name']} failed ({fk or 'other'})")
            candidates.append({
                "agent_id": c.get("agent_id"),
                "name": c.get("name"),
                "rank": c.get("rank"),
                "selected": c.get("agent_id") == comp_result.get("winner_id"),
                "model": c.get("model_used"),
                "verify_passed": c.get("verify_passed"),
                "failure_kind": fk or ("" if c.get("verify_passed") else "other"),
                "attempts": int(c.get("attempts") or 1),
                "partial_files": list(c.get("partial_files") or [])[:8],
                "score": c.get("score"),
                "lines": f"+{c.get('lines_added', 0)}/-{c.get('lines_deleted', 0)}",
                "files": (c.get("files") or [])[:8],
            })
    else:
        for r in comp_result.get("rows") or []:
            fk = str(r.get("failure_kind") or "")
            if r.get("out_of_scope"):
                risks.append(f"{r['name']} touched out-of-scope: {', '.join(r['out_of_scope'][:3])}")
                if not fk:
                    fk = "out_of_scope"
            if not r.get("verify_passed"):
                if fk == "blocked_by_dependency" and r.get("depends_on_agent"):
                    risks.append(f"{r['name']} skipped verification (depends on {r['depends_on_agent']})")
                elif fk == "rate_limit":
                    risks.append(f"{r['name']} hit rate limit (infra failure)")
                elif fk == "timeout":
                    risks.append(f"{r['name']} timed out (infra failure)")
                elif fk == "verify_failed":
                    risks.append(f"{r['name']} failed verification")
                else:
                    risks.append(f"{r['name']} failed ({fk or 'other'})")
            candidates.append({
                "agent_id": r.get("agent_id"),
                "name": r.get("name"),
                "model": r.get("model_used"),
                "verify_passed": r.get("verify_passed"),
                "verify_status_label": r.get("verify_status_label") or "",
                "depends_on_agent": r.get("depends_on_agent") or "",
                "failure_kind": fk or ("" if r.get("verify_passed") else "other"),
                "attempts": int(r.get("attempts") or 1),
                "partial_files": list(r.get("partial_files") or [])[:8],
                "lines": f"+{r.get('lines_added', 0)}/-{r.get('lines_deleted', 0)}",
                "files": (r.get("files") or [])[:8],
                "out_of_scope": (r.get("out_of_scope") or [])[:4],
            })

    summary = _redact(str(comp_result.get("summary") or ""))[:300]
    diff_excerpt = _redact(str(comp_result.get("diff") or ""))[: max(400, max_chars // 2)]
    win_id = comp_result.get("winner_id")
    sel_cand = next((c for c in candidates if c.get("agent_id") == win_id), None)
    acc_clean = [_redact(str(c).strip())[:220] for c in (acceptance_criteria or [])[:8] if str(c).strip()]
    deg_items, deg_count = redact.merge_degraded_items([], comp_result.get("degraded"))
    report = {
        "mode": mode,
        "overall": overall,
        "prompt": _redact(prompt)[:300],
        "summary": summary,
        "winner_id": win_id,
        "selected_by_user": bool(comp_result.get("selected_by_user")),
        "selected_candidate": sel_cand,
        "candidates": candidates[:8],
        "conflicts": conflicts[:12],
        "acceptance_criteria": acc_clean,
        "risks": [_redact(rk)[:160] for rk in risks[:8]],
        "degraded": deg_items,
        "degraded_count": deg_count,
        "diff_excerpt": diff_excerpt,
    }
    return redact.redact_obj(report)

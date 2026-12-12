"""Comparator & summarizer (`comp`) supporting Split and Race modes."""

import os
import shutil
import subprocess
from pathlib import Path

import runner

SKIP_COPY = {".git", ".venv", "__pycache__", ".agent-orch", "node_modules", ".pytest_cache", "agent_orch.egg-info"}


def prepare_race_workdir(cwd: Path, run_id: str, agent_id: str) -> Path:
    """Create an isolated workspace copy with baseline git commit for Race mode."""
    target = cwd / ".agent-orch" / "race" / run_id / agent_id
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    target.mkdir(parents=True, exist_ok=True)
    for item in cwd.iterdir():
        if item.name in SKIP_COPY or item.name.endswith(".egg-info"):
            continue
        dest = target / item.name
        if item.is_dir():
            shutil.copytree(item, dest, ignore=shutil.ignore_patterns(*SKIP_COPY, "*.pyc"))
        elif item.is_file():
            shutil.copy2(item, dest)
    git_bin = shutil.which("git")
    if git_bin:
        for args in (
            ["init"],
            ["config", "user.email", "race@agent-orch"],
            ["config", "user.name", "agent-orch"],
            ["add", "-A"],
            ["commit", "-m", "race-base", "--allow-empty"],
        ):
            subprocess.run([git_bin, *args], cwd=target, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return target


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
            staged.append({"path": clean_rel, "content": fp.read_text(encoding="utf-8", errors="replace"), "size": fp.stat().st_size})
        except OSError:
            continue
    return staged


def apply_files(cwd: Path, staged: list[dict]) -> list[str]:
    """Write confirmed staged file contents into target workspace cwd safely."""
    root = cwd.resolve()
    applied: list[str] = []
    for item in staged:
        rel = Path(str(item.get("path") or "")).as_posix().lstrip("/")
        if not rel or rel.startswith(".."):
            continue
        dest = (root / rel).resolve()
        if not dest.is_relative_to(root):
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(str(item.get("content") or ""), encoding="utf-8")
        applied.append(rel)
    return applied


def _agent_feedback(agent: dict, collisions: set[str]) -> str:
    reasons: list[str] = []
    status = agent.get("status")
    v_code = agent.get("verify_exit_code")
    v_err = (agent.get("verify_error") or "").strip()
    oos = agent.get("out_of_scope_files") or []
    files = agent.get("files_changed") or []
    hit = [f for f in files if f in collisions]
    if status in ("fail", "error", "timeout", "stopped"):
        if v_code not in (None, 0):
            reasons.append(f"Verify command exited {v_code}: {v_err.splitlines()[-1] if v_err else 'check verify log'}")
        elif v_err:
            reasons.append(v_err.splitlines()[-1])
        else:
            reasons.append(f"Worker ended with status={status}")
    if oos:
        reasons.append(f"Touched out-of-scope files: {', '.join(oos[:5])}")
    if hit:
        reasons.append(f"File collision on {', '.join(hit[:4])}; coordinate boundaries")
    return " | ".join(reasons)


def compare_split(cwd: str, agents: list[dict]) -> dict:
    """Compare all active Split-mode agents, flag collisions, and generate verdict + retry hints."""
    active = [a for a in agents if a.get("assigned") or a.get("status") not in ("idle", None)]
    file_owners: dict[str, list[str]] = {}
    for a in active:
        for f in a.get("files_changed") or []:
            file_owners.setdefault(f, []).append(a["id"])
    collisions = {f: owners for f, owners in file_owners.items() if len(owners) > 1}
    collision_set = set(collisions.keys())

    rows: list[dict] = []
    diff_chunks: list[str] = []
    verify_chunks: list[str] = []
    all_files: dict[str, dict] = {}
    failing: list[dict] = []

    for a in active:
        st = a.get("status") or "idle"
        v_code = a.get("verify_exit_code")
        v_ok = st == "pass" and (v_code in (None, 0))
        fb = _agent_feedback(a, collision_set)
        if not v_ok:
            failing.append({"agent_id": a["id"], "name": a["name"], "reason": fb or f"status {st}"})
        rows.append({
            "agent_id": a["id"],
            "name": a["name"],
            "model_used": a.get("model_used") or a.get("model") or "",
            "status": st,
            "duration_sec": a.get("duration_sec") or 0.0,
            "files": a.get("files_changed") or [],
            "out_of_scope": a.get("out_of_scope_files") or [],
            "verify_passed": v_ok,
            "verify_exit_code": v_code,
            "collision_files": [f for f in (a.get("files_changed") or []) if f in collision_set],
            "retry_feedback": fb,
        })
        for f in a.get("files_changed") or []:
            entry = all_files.setdefault(f, {"path": f, "agents": [], "collision": False})
            entry["agents"].append(a["name"])
            entry["collision"] = len(entry["agents"]) > 1
        if a.get("diff"):
            diff_chunks.append(f"=== {a['name']} ({a.get('model_used') or a.get('model')}) ===\n{a['diff']}")
        v_head = f"[{a['name']}] status={st} verify_cmd={a.get('verify_cmd') or 'none'} exit={v_code}"
        verify_chunks.append(f"{v_head}\n{a.get('verify_error') or 'OK'}" if a.get("verify_error") else v_head)

    overall = "PASS" if active and not failing and not collisions else "FAIL"
    summary = (
        f"All {len(rows)} agent(s) passed verification with zero file collisions."
        if overall == "PASS"
        else f"{len(failing)} failing agent(s), {len(collisions)} file collision(s)."
    )
    return {
        "mode": "split",
        "overall": overall,
        "summary": summary,
        "rows": rows,
        "file_table": sorted(all_files.values(), key=lambda x: x["path"]),
        "collisions": collisions,
        "failing_agents": failing,
        "diff": "\n\n".join(diff_chunks),
        "verify_log": "\n\n".join(verify_chunks),
        "staged_files": [],
    }


def compare_race(cwd: str, agents: list[dict], winner_id: str | None = None) -> dict:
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
        diff_lines = len(diff_txt.splitlines())
        dur = float(a.get("duration_sec") or 0.0)
        score = (100.0 if v_ok else 0.0) - (15.0 * len(oos)) + (5.0 if files else -10.0) + max(0.0, 10.0 - dur / 5.0)
        notes = []
        notes.append("verify pass" if v_ok else f"fail (exit={v_code})")
        notes.append(f"{len(files)} file(s), {diff_lines} diff lines")
        if oos:
            notes.append(f"{len(oos)} out-of-scope")
        scored.append({
            "agent_id": a["id"],
            "name": a["name"],
            "model_used": a.get("model_used") or a.get("model") or "",
            "status": st,
            "duration_sec": round(dur, 2),
            "verify_passed": v_ok,
            "verify_exit_code": v_code,
            "files": files,
            "diff_lines": diff_lines,
            "score": round(score, 1),
            "notes": "; ".join(notes),
            "retry_feedback": _agent_feedback(a, set()),
            "race_workdir": a.get("race_workdir") or "",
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
    if winner and winner.get("race_workdir"):
        staged = collect_staged_files(Path(winner["race_workdir"]), winner.get("files") or [])

    any_pass = any(r["verify_passed"] for r in scored)
    overall = "PASS" if any_pass else "FAIL"
    summary = (
        f"Winner: {winner['name']} ({winner['model_used']}) ranked #1 with score {winner['score']}."
        if winner
        else "No race candidates ran."
    )
    failing = [{"agent_id": r["agent_id"], "name": r["name"], "reason": r["notes"]} for r in scored if not r["verify_passed"]]
    return {
        "mode": "race",
        "overall": overall,
        "summary": summary,
        "winner_id": winner["agent_id"] if winner else None,
        "candidates": scored,
        "failing_agents": failing,
        "diff": "\n\n".join(diff_chunks),
        "verify_log": "\n\n".join(verify_chunks),
        "staged_files": staged,
    }

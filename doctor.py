"""Offline (<30s) and opt-in live diagnostic suite for `orch doctor`."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import tempfile
import time
from typing import Callable

import brain_adapter
import failover
import fs_utils
import model_config
import redact
import runner
import safety
import sandbox

APP_ROOT = Path(__file__).resolve().parent

_PROVIDER_ENV_HINTS: dict[str, tuple[str, ...]] = {
    "google": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "nvidia": ("NVIDIA_API_KEY", "NGC_API_KEY"),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
    "groq": ("GROQ_API_KEY",),
    "mistral": ("MISTRAL_API_KEY",),
}
_NO_AUTH_PROVIDERS = {"opencode", "ollama", "fake"}
_AUTH_SPLIT_RE = re.compile(r"\s{2,}|\t+")


def _run_short(cmd: list[str], cwd: Path | None = None, timeout: int = 8) -> tuple[int, str]:
    try:
        res = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return res.returncode, ((res.stdout or "") + ("\n" + res.stderr if res.stderr else "")).strip()
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, str(exc)


def _check_port(port: int, cwd: Path) -> dict:
    lock_info = safety.is_locked_by_other(cwd)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        in_use = s.connect_ex(("127.0.0.1", int(port))) == 0
    if not in_use:
        return {
            "id": "port",
            "status": "OK",
            "summary": f"127.0.0.1:{port} is free",
            "hint": "",
            "detail": {"port": port, "in_use": False},
        }
    if lock_info:
        return {
            "id": "port",
            "status": "WARN",
            "summary": f"127.0.0.1:{port} occupied by active agent-orch pid={lock_info.get('pid')}",
            "hint": f"Use existing UI or start on another port: orch ui --port {port + 1}",
            "detail": {"port": port, "in_use": True, "lock_pid": lock_info.get("pid")},
        }
    return {
        "id": "port",
        "status": "WARN",
        "summary": f"127.0.0.1:{port} is already bound",
        "hint": f"Stop listener on {port} or pass --port {port + 1}",
        "detail": {"port": port, "in_use": True},
    }


def _parse_auth_provider_names(raw: str) -> list[str]:
    names: list[str] = []
    for line in (raw or "").splitlines():
        s = line.strip()
        if not s:
            continue
        first_col = _AUTH_SPLIT_RE.split(s)[0].strip()
        # Drop parenthetical host note like "MiniMax (minimax.io)" -> "minimax"
        clean = first_col.split("(", 1)[0].strip().lower()
        if clean and clean not in names:
            names.append(clean)
    return names


def collect_chain_models(cfg: dict) -> list[str]:
    seen: list[str] = []
    chains = cfg.get("chains") if isinstance(cfg.get("chains"), dict) else {}
    tiers = cfg.get("tiers") if isinstance(cfg.get("tiers"), dict) else {}
    for src_list in list(chains.values()):
        for m in (src_list or []):
            ms = str(m or "").strip()
            if ms and ms not in seen:
                seen.append(ms)
    for m in tiers.values():
        ms = str(m or "").strip()
        if ms and ms not in seen:
            seen.append(ms)
    return seen


def run_doctor(
    cwd: str | Path = ".",
    port: int = 7860,
    live: bool = False,
    confirm_live_fn: Callable[[list[str]], bool] | None = None,
    out_dir: str | Path | None = None,
    run_cmd_fn: Callable[..., tuple[int, str]] | None = None,
    models_fn: Callable[[], list[str]] | None = None,
    probe_fn: Callable[..., str] | None = None,
    link_fn: Callable[[str], dict] | None = None,
    home_dir: Path | None = None,
) -> dict:
    """Execute offline diagnostics (<30s) and optional confirmed live model probes."""
    t0 = time.monotonic()
    ws = Path(cwd).expanduser().resolve()
    cfg = runner.load_config()
    cmd_exec = run_cmd_fn or _run_short
    checks: list[dict] = []

    # 1. Versions: Python, Git, OpenCode
    py_ver = platform.python_version()
    git_bin = shutil.which("git")
    oc_bin_cfg = str(cfg.get("opencode_bin", "opencode") or "opencode")
    oc_bin = shutil.which(oc_bin_cfg)
    git_rc, git_out = cmd_exec([git_bin, "--version"]) if git_bin else (-1, "missing")
    oc_rc, oc_out = cmd_exec([oc_bin, "--version"]) if oc_bin else (-1, "missing")
    ver_fail = (git_rc != 0) or (oc_rc != 0)
    ver_status = "FAIL" if ver_fail else "OK"
    checks.append({
        "id": "versions",
        "status": ver_status,
        "summary": f"Python {py_ver}; {git_out.splitlines()[0] if git_rc == 0 else 'git missing'}; {oc_out.splitlines()[0] if oc_rc == 0 else 'opencode missing'}",
        "hint": "Install missing git/opencode CLI binaries on PATH." if ver_fail else "",
        "detail": {"python": py_ver, "git": git_out if git_rc == 0 else "missing", "opencode": oc_out if oc_rc == 0 else "missing"},
    })

    # 2. Config validity + override sources
    base_cfg = runner.load_base_config()
    over_cfg = runner.load_overrides()
    sources = model_config.tier_sources(base_cfg=base_cfg, over_cfg=over_cfg)
    limits = safety.runtime_limits(cfg)
    timeouts = failover.resolve_timeouts(cfg)
    retention = sandbox.retention_config(cfg)
    cfg_ok = bool(base_cfg) and bool(cfg.get("tiers"))
    checks.append({
        "id": "config",
        "status": "OK" if cfg_ok else "FAIL",
        "summary": f"tiers={len(cfg.get('tiers') or {})}, overrides={sum(1 for v in sources.values() if v == 'UI override')}, max_parallel={limits['max_parallel_agents']}",
        "hint": "Check config.yaml tiers/chains syntax." if not cfg_ok else "",
        "detail": {"tier_sources": sources, "limits": limits, "timeouts": timeouts, "retention": retention},
    })

    # 3. OpenCode auth presence per provider used in chains/tiers (NAMES ONLY, NEVER VALUES)
    all_cfg_models = collect_chain_models(cfg)
    needed_providers = sorted({failover.provider_of(m) for m in all_cfg_models if failover.provider_of(m)})
    if oc_bin:
        auth_rc, auth_raw = cmd_exec([oc_bin, "auth", "list"])
    else:
        auth_rc, auth_raw = (-1, "")
    stored_names = _parse_auth_provider_names(auth_raw) if auth_rc == 0 else []
    env_present_names: list[str] = []
    pass_vars = {str(k) for k in (cfg.get("env_passthrough") or []) if str(k).strip()}
    for prov, evs in _PROVIDER_ENV_HINTS.items():
        if any(os.environ.get(v) for v in evs):
            env_present_names.append(prov)
    pass_present_vars = sorted(v for v in pass_vars if os.environ.get(v))
    missing_auth = [
        p for p in needed_providers
        if p not in _NO_AUTH_PROVIDERS and p not in stored_names and p not in env_present_names
    ]
    auth_status = "WARN" if missing_auth or auth_rc != 0 else "OK"
    checks.append({
        "id": "auth",
        "status": auth_status,
        "summary": f"stored_providers={stored_names}; env_providers={env_present_names}" + (f"; missing={missing_auth}" if missing_auth else ""),
        "hint": f"Run `opencode auth login` for {', '.join(missing_auth)} or set passthrough env keys." if missing_auth else "",
        "detail": {
            "needed_providers": needed_providers,
            "stored_providers": stored_names,
            "env_providers": env_present_names,
            "env_passthrough_present_names": pass_present_vars,
            "missing_providers": missing_auth,
        },
    })

    # 4. Every chain/tier model exists in `opencode models`
    discovered = models_fn() if models_fn else model_config.discover_models(refresh=True)
    disc_set = set(discovered)
    missing_models = [m for m in all_cfg_models if m not in disc_set] if disc_set else list(all_cfg_models)
    if not all_cfg_models or not disc_set:
        m_status = "FAIL"
        m_hint = "No models discovered; run `opencode models` or configure model_presets in config.yaml."
    elif missing_models:
        m_status = "WARN"
        m_hint = f"Remove or replace unavailable model(s): {', '.join(missing_models[:5])}"
    else:
        m_status = "OK"
        m_hint = ""
    checks.append({
        "id": "chain_models",
        "status": m_status,
        "summary": f"{len(all_cfg_models) - len(missing_models)}/{len(all_cfg_models)} configured chain/tier model(s) present ({len(disc_set)} discovered)",
        "hint": m_hint,
        "detail": {"total_configured": len(all_cfg_models), "discovered_count": len(disc_set), "missing_models": missing_models},
    })

    # 5. Port availability
    checks.append(_check_port(port, ws))

    # 6. Workspace git state
    if not ws.is_dir():
        checks.append({
            "id": "workspace_git",
            "status": "FAIL",
            "summary": f"Workspace missing: {ws}",
            "hint": "Pass a valid existing directory via --cwd.",
            "detail": {"exists": False},
        })
        git_root = None
    else:
        git_root = sandbox.git_repo_root(ws)
        if git_root and git_bin:
            st_rc, st_out = cmd_exec([git_bin, "status", "--porcelain"], cwd=git_root)
            dirty_cnt = len([ln for ln in st_out.splitlines() if ln.strip()]) if st_rc == 0 else -1
            br_rc, br_out = cmd_exec([git_bin, "rev-parse", "--abbrev-ref", "HEAD"], cwd=git_root)
            branch = br_out.strip() if br_rc == 0 else "(unborn/detached)"
            checks.append({
                "id": "workspace_git",
                "status": "OK",
                "summary": f"Git repo ({branch}), dirty_entries={dirty_cnt}",
                "hint": "",
                "detail": {"is_git_repo": True, "branch": branch, "dirty_count": dirty_cnt},
            })
        else:
            checks.append({
                "id": "workspace_git",
                "status": "WARN",
                "summary": "Non-git directory (will use temp copy-sandbox fallback instead of worktrees)",
                "hint": "Initialize git (`git init`) for faster git worktree isolation.",
                "detail": {"is_git_repo": False},
            })

    # 7. %USERPROFILE%\.git hazard (READ-ONLY)
    h_dir = (home_dir or Path.home()).resolve()
    home_git = h_dir / ".git"
    has_home_git = home_git.exists()
    checks.append({
        "id": "home_git_hazard",
        "status": "WARN" if has_home_git else "OK",
        "summary": f"Detected {home_git} (guarded via git_repo_root; untouched)" if has_home_git else f"No {home_git} hazard detected",
        "hint": f"Ancestor {home_git} can confuse bare git invocations outside project repos; review manually (never auto-deleted)." if has_home_git else "",
        "detail": {"present": has_home_git, "path": str(home_git)},
    })

    # 8. Stale locks, worker PIDs, and worktrees
    lock_fp = safety.lock_file_path(ws)
    live_lock = safety.is_locked_by_other(ws)
    stale_lock = lock_fp.exists() and not live_lock and not safety.has_server_lock(ws)
    pids_fp = ws / ".orch" / "pids.json"
    stale_pids: list[int] = []
    if pids_fp.is_file():
        try:
            for item in json.loads(pids_fp.read_text(encoding="utf-8")) or []:
                pid = int(item.get("pid") or 0)
                if pid > 0 and not safety._process_alive(pid):
                    stale_pids.append(pid)
        except (OSError, ValueError):
            pass
    work_dir = ws / ".orch" / "work"
    worktree_dirs = [d.name for d in work_dir.iterdir() if d.is_dir()] if work_dir.is_dir() else []
    stale_rt = stale_lock or bool(stale_pids) or (bool(worktree_dirs) and not live_lock)
    checks.append({
        "id": "stale_runtime",
        "status": "WARN" if stale_rt else "OK",
        "summary": f"stale_lock={stale_lock}, stale_pids={len(stale_pids)}, leftover_work_runs={len(worktree_dirs)}",
        "hint": "Stop active UI or restart `orch ui --cwd <ws>` cleanly to prune stale locks/worktrees." if stale_rt else "",
        "detail": {"stale_lock": stale_lock, "live_lock_pid": (live_lock or {}).get("pid"), "stale_pids": stale_pids, "work_runs": worktree_dirs},
    })

    # 9. Antigravity link state
    if link_fn:
        link_info = link_fn(str(ws))
    else:
        link_info = brain_adapter.AntigravityBrainAdapter(brain_adapter.StandaloneBrainAdapter()).check_link(str(ws))
    checks.append({
        "id": "antigravity_link",
        "status": "OK" if link_info.get("available") else "WARN",
        "summary": f"mode={link_info.get('mode')}; {link_info.get('reason')}",
        "hint": "Launch from an Antigravity-integrated terminal for IDE Handoff, or continue in Standalone mode." if not link_info.get("available") else "",
        "detail": link_info,
    })

    # 10. Temp leftovers (.orch/tmp and %TEMP%/orch_*)
    orch_tmp = ws / ".orch" / "tmp"
    ws_tmp_cnt = len(list(orch_tmp.iterdir())) if orch_tmp.is_dir() else 0
    sys_tmp = Path(tempfile.gettempdir())
    sys_orch_dirs = [p.name for p in sys_tmp.glob("orch_*")] if sys_tmp.is_dir() else []
    tot_tmp = ws_tmp_cnt + len(sys_orch_dirs)
    checks.append({
        "id": "temp_leftovers",
        "status": "WARN" if tot_tmp > 0 else "OK",
        "summary": f".orch/tmp={ws_tmp_cnt}, system_temp(orch_*)={len(sys_orch_dirs)}",
        "hint": "Remove stale temp folders once no runs are active." if tot_tmp > 0 else "",
        "detail": {"workspace_tmp": ws_tmp_cnt, "system_orch_tmp_count": len(sys_orch_dirs)},
    })

    # 11. Disk usage vs retention
    clean_preview = sandbox.clean_workspace(ws, apply=False, cfg=cfg) if ws.is_dir() else {"would_delete": [], "protected_backups": [], "reclaimed_bytes": 0}
    total_artifact_bytes = 0
    for sub in (ws / ".orch", ws / ".agent-orch"):
        if sub.is_dir():
            sz, _ = sandbox._dir_size_and_latest_mtime(sub)
            total_artifact_bytes += sz
    exp_cnt = len(clean_preview.get("would_delete") or [])
    checks.append({
        "id": "disk_retention",
        "status": "WARN" if exp_cnt > 0 else "OK",
        "summary": f"artifacts={round(total_artifact_bytes / (1024 * 1024), 2)} MiB; expired_candidates={exp_cnt} ({clean_preview.get('reclaimed_bytes', 0)} B); protected_backups={len(clean_preview.get('protected_backups') or [])}",
        "hint": "Run `orch clean` (dry-run) or `orch clean --apply` to reclaim expired artifacts." if exp_cnt > 0 else "",
        "detail": {
            "total_bytes": total_artifact_bytes,
            "retention": retention,
            "expired_count": exp_cnt,
            "reclaimable_bytes": clean_preview.get("reclaimed_bytes", 0),
            "protected_backups": len(clean_preview.get("protected_backups") or []),
        },
    })

    # 12. Optional --live probe (requires explicit y/N confirmation)
    if live:
        chains = cfg.get("chains") if isinstance(cfg.get("chains"), dict) else {}
        probe_models: list[str] = []
        for lst in chains.values():
            for m in (lst or []):
                ms = str(m or "").strip()
                if ms and ms not in probe_models:
                    probe_models.append(ms)
        confirmed = bool(confirm_live_fn(probe_models)) if confirm_live_fn else False
        if not confirmed:
            checks.append({
                "id": "live_probes",
                "status": "WARN",
                "summary": "Live model probe skipped (user declined y/N confirmation)",
                "hint": "",
                "detail": {"confirmed": False, "models": probe_models},
            })
        else:
            p_fn = probe_fn or runner.run_prompt
            results: list[dict] = []
            pass_cnt = 0
            for m in probe_models:
                try:
                    out = p_fn("Reply with OK.", cwd=str(ws), model=m, timeout=15)
                    ok = bool(str(out or "").strip())
                    if ok:
                        pass_cnt += 1
                    results.append({"model": m, "ok": ok, "detail": "OK" if ok else "Empty response"})
                except Exception as exc:
                    results.append({"model": m, "ok": False, "detail": redact.redact_secrets(str(exc)[:140])})
            if not results or pass_cnt == 0:
                l_status = "FAIL"
            elif pass_cnt < len(results):
                l_status = "WARN"
            else:
                l_status = "OK"
            checks.append({
                "id": "live_probes",
                "status": l_status,
                "summary": f"Live probes: {pass_cnt}/{len(results)} model(s) responded",
                "hint": "Check API auth/quota for failing chain models." if l_status != "OK" else "",
                "detail": {"confirmed": True, "results": results},
            })

    has_fail = any(c["status"] == "FAIL" for c in checks)
    has_warn = any(c["status"] == "WARN" for c in checks)
    overall = "FAIL" if has_fail else ("WARN" if has_warn else "OK")
    ts_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    report = redact.redact_obj({
        "timestamp_utc": ts_utc,
        "overall": overall,
        "elapsed_sec": round(time.monotonic() - t0, 3),
        "cwd": str(ws),
        "live": bool(live),
        "checks": checks,
    })

    rep_dir = Path(out_dir).resolve() if out_dir else (APP_ROOT / "docs" / "audit_logs" / "doctor")
    rep_dir.mkdir(parents=True, exist_ok=True)
    rep_path = rep_dir / f"doctor_{ts_slug}.json"
    rep_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    report["report_path"] = str(rep_path)
    return report


def format_table(report: dict) -> str:
    """Format doctor checks cleanly as a compact readable plain-text table."""
    lines = [
        f"agent-orch doctor [{report.get('overall')}] ({report.get('elapsed_sec')}s) cwd={report.get('cwd')}",
        f"{'Check':<18} {'Status':<6} {'Summary'}",
        f"{'-'*18} {'-'*6} {'-'*56}",
    ]
    for c in report.get("checks") or []:
        lines.append(f"{str(c.get('id')):<18} {str(c.get('status')):<6} {c.get('summary')}")
        if c.get("hint"):
            lines.append(f"{'':<26} -> Fix: {c.get('hint')}")
    lines.append(f"Report JSON: {report.get('report_path')}")
    return "\n".join(lines)

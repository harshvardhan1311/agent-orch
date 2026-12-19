"""OpenCode CLI worker runner with streaming logs, scoped git diff, fake mode, and verification."""

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

import yaml

import redact
import safety

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07")
SKIP_DIRS = (".agent-orch", ".orch", ".venv", "__pycache__", "node_modules", ".pytest_cache", "dist")
_GIT_EXCLUDES = [
    ":(exclude).agent-orch",
    ":(exclude).orch",
    ":(exclude).venv",
    ":(exclude)dist",
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/*.pyc",
    ":(exclude,glob)**/node_modules/**",
    ":(exclude,glob)**/.pytest_cache/**",
    ":(exclude,glob)**/*.egg-info/**",
]
_FAKE_WRITE_RE = re.compile(r"\[FAKE_WRITE=([^:\]]+):([^\]]*)\]")
_FAKE_OOS_RE = re.compile(r"\[FAKE_OOS=([^\]]+)\]")
_FAKE_DELAY_RE = re.compile(r"\[FAKE_DELAY=([0-9.]+)\]")
_FAKE_LIMIT_RE = re.compile(r"\[FAKE_LIMIT=([^\]]+)\]")
_FATAL_OUTPUT_RE = re.compile(
    r"(rate limit exceeded|too many requests|requests per minute|quota exceeded|resource_exhausted|"
    r"free usage limit|usage limit reached|"
    r"is no longer available|please retry in \d+[hm]|invalid api key|authentication failed|model_not_found)",
    re.I,
)
_LOG = logging.getLogger("agent_orch.runner")


def _record_callback_error(exc: Exception, label: str, seen: set[str], counter: list[int]) -> None:
    counter[0] += 1
    safe_err = redact.redact_secrets(f"{type(exc).__name__}: {exc}")
    key = f"{label}:{safe_err}"
    if key not in seen:
        seen.add(key)
        _LOG.warning("Worker %s callback failed: %s", label, safe_err)


def _build_opencode_cmd(binary: str, model: str, attach_url: str, auto: bool = False) -> list[str]:
    """Build OpenCode CLI argv isolated from external shared daemon state unless attach_url is configured."""
    cmd = [binary, "run", "-m", model]
    if auto:
        cmd.append("--auto")
    cmd.append("--archived")
    if attach_url:
        cmd.extend(["--server", attach_url])
    else:
        cmd.append("--standalone")
    return cmd


def config_path() -> Path:
    return Path(__file__).resolve().parent / "config.yaml"


def overrides_path() -> Path:
    return Path(__file__).resolve().parent / ".agent-orch" / "overrides.yaml"


def _deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_base_config() -> dict:
    """Load untouched base config.yaml relative to runner.py."""
    data = yaml.safe_load(config_path().read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def load_overrides() -> dict:
    """Load UI/CLI overrides overlay from .agent-orch/overrides.yaml without touching config.yaml."""
    p = overrides_path()
    if not p.is_file():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}


def load_config() -> dict:
    """Load base config.yaml overlaid with .agent-orch/overrides.yaml."""
    return _deep_merge(load_base_config(), load_overrides())


def strip_ansi(text: str) -> str:
    """Remove ANSI terminal escape sequences for clean UI and prompt rendering."""
    return ANSI_RE.sub("", text or "")


def _tail(text: str | bytes | None, n: int) -> str:
    text = text.decode("utf-8", errors="replace") if isinstance(text, bytes) else (text or "")
    return "\n".join(text.splitlines()[-n:]) if n > 0 else ""


def repo_files(cwd: str | Path, limit: int = 35) -> list[str]:
    """List non-hidden, non-ignored relative workspace file paths up to limit."""
    root = Path(cwd).resolve()
    if not root.is_dir():
        return []
    found: list[str] = []
    queue: list[Path] = [Path()]
    skip = set(SKIP_DIRS) | {".git"}
    while queue and len(found) < limit:
        rel = queue.pop(0)
        try:
            entries = sorted((root / rel).iterdir(), key=lambda x: x.name.lower())
        except OSError:
            continue
        for p in entries:
            if p.name.startswith(".") or p.name in skip or p.name.endswith(".egg-info"):
                continue
            child = rel / p.name
            if p.is_dir():
                queue.append(child)
            elif p.is_file():
                found.append(child.as_posix())
                if len(found) >= limit:
                    break
    return found[:limit]


def _build_prompt(
    task_spec: str,
    target_files: list[str] | None,
    context_paths: list[str] | None = None,
    context_block: str = "",
) -> str:
    scope = f"Modify ONLY: {', '.join(target_files)}." if target_files else "Modify only the minimal files needed."
    os_hint = "Windows (use Windows-compatible commands; never use grep, test -f, or /tmp)." if os.name == "nt" else "POSIX shell."
    parts = [
        f"Task: {task_spec}",
        "",
        "Constraints:",
        f"- {scope}",
        f"- Environment: {os_hint}",
        "- Do not make unrelated edits or refactors.",
        "- Complete runnable code only; no TODOs or placeholders.",
    ]
    if context_paths:
        parts.append(f"- Attached context paths: {', '.join(context_paths)}")
    if (context_block or "").strip():
        parts.extend(["", "Attached context:", context_block.strip()])
    return "\n".join(parts)


def _is_path_allowed(rel_path: str, allowed_specs: set[str]) -> bool:
    if not allowed_specs:
        return True
    norm = Path(rel_path).as_posix().removeprefix("./")
    for spec in allowed_specs:
        s = Path(spec).as_posix().removeprefix("./").rstrip("/")
        if not s:
            continue
        if norm == s or norm.startswith(f"{s}/"):
            return True
    return False


def _git_cmd(git_bin: str, args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [git_bin, "-c", "core.longpaths=true", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _safe_home_dir() -> Path | None:
    try:
        return Path.home().resolve()
    except (OSError, RuntimeError):
        return None


def _safe_git_toplevel(git_bin: str, cwd: Path) -> Path | None:
    cwd_res = cwd.resolve()
    home = _safe_home_dir()
    if home is not None and cwd_res == home:
        return None
    if (cwd_res / ".git").exists():
        return cwd_res
    p = _git_cmd(git_bin, ["rev-parse", "--show-toplevel"], cwd_res)
    top_raw = p.stdout.strip()
    if p.returncode != 0 or not top_raw:
        return None
    top_path = Path(top_raw).resolve()
    if top_path != cwd_res:
        import tempfile
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if (home is not None and top_path == home) or tmp_root.is_relative_to(top_path):
            return None
    return top_path


def snapshot_git_status(cwd: Path) -> set[str]:
    """Capture currently dirty/untracked relative paths before launching a worker."""
    git_bin = shutil.which("git")
    if not git_bin or not cwd.is_dir():
        return set()
    top_path = _safe_git_toplevel(git_bin, cwd)
    if not top_path:
        return set()
    cwd_res = cwd.resolve()
    prefix = f"{cwd_res.relative_to(top_path).as_posix()}/" if cwd_res != top_path and cwd_res.is_relative_to(top_path) else ""
    cmd = ["-c", "core.quotepath=false", "status", "--porcelain", "-uall", "--", ".", *_GIT_EXCLUDES]
    st = _git_cmd(git_bin, cmd, cwd_res)
    out: set[str] = set()
    for line in st.stdout.splitlines():
        if len(line) > 3:
            rel = Path(line[3:].split(" -> ")[-1].strip().strip('"')).as_posix().removeprefix(prefix)
            if not any(seg in SKIP_DIRS or seg.endswith(".egg-info") for seg in Path(rel).parts) and not rel.endswith(".pyc"):
                out.add(rel)
    return out


def _untracked_diff(cwd: Path, files: list[str], budget: int) -> str:
    if budget <= 0:
        return ""
    chunks: list[str] = []
    for rel in files:
        fp = cwd / rel
        if not fp.is_file() or fp.stat().st_size > 65536:
            continue
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
            body = "\n".join(f"+{ln}" for ln in lines[:120])
            chunks.append(f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n--- /dev/null\n+++ b/{rel}\n@@ -0,0 +1,{len(lines)} @@\n{body}")
        except OSError:
            continue
    return "\n".join(chunks)[:budget]


def _collect_git_detailed(
    cwd: Path,
    target_files: list[str] | None,
    max_diff: int,
    baseline: set[str] | None = None,
) -> dict:
    git_bin = shutil.which("git")
    empty = {
        "method": "",
        "created": [],
        "modified": [],
        "deleted": [],
        "files_changed": [],
        "out_of_scope_files": [],
        "diff_stat": "",
        "diff_preview": "",
        "skipped_files": [],
        "notes": [],
    }
    if not git_bin:
        return empty
    cwd_res = cwd.resolve()
    top_path = _safe_git_toplevel(git_bin, cwd_res)
    if not top_path:
        return empty
    prefix = f"{cwd_res.relative_to(top_path).as_posix()}/" if cwd_res != top_path and cwd_res.is_relative_to(top_path) else ""
    cmd = ["-c", "core.quotepath=false", "status", "--porcelain", "-uall", "--", ".", *_GIT_EXCLUDES]
    untracked: list[str] = []
    changed: list[str] = []
    created: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    for line in _git_cmd(git_bin, cmd, cwd_res).stdout.splitlines():
        if len(line) <= 3:
            continue
        code = line[:2]
        rel = Path(line[3:].split(" -> ")[-1].strip().strip('"')).as_posix().removeprefix(prefix)
        if any(seg in SKIP_DIRS or seg.endswith(".egg-info") for seg in Path(rel).parts) or rel.endswith(".pyc") or safety.is_opencode_injected_path(cwd_res / rel):
            continue
        changed.append(rel)
        if line.startswith("??"):
            untracked.append(rel)
            created.append(rel)
        elif "D" in code:
            deleted.append(rel)
        elif "A" in code:
            created.append(rel)
        else:
            modified.append(rel)

    if baseline is not None:
        base_set = set(baseline)
        changed = [f for f in changed if f not in base_set]
        created = [f for f in created if f not in base_set]
        modified = [f for f in modified if f not in base_set]
        deleted = [f for f in deleted if f not in base_set]

    changed = changed[:200]
    allowed = {Path(p).as_posix() for p in (target_files or []) if p}
    oos = [f for f in changed if allowed and not _is_path_allowed(f, allowed)]

    if not changed:
        return {**empty, "method": "git"}

    untracked_set = set(untracked)
    tracked_changed = [f for f in changed if f not in untracked_set]
    stat = ""
    diff = ""
    if tracked_changed:
        stat = _git_cmd(git_bin, ["diff", "--stat", "--", *tracked_changed], cwd_res).stdout.strip()
        diff = redact.redact_secrets(_git_cmd(git_bin, ["diff", "--", *tracked_changed], cwd_res).stdout)[:max_diff]

    new_files = [f for f in changed if f in untracked_set]
    if new_files and len(diff) < max_diff:
        new_diff = redact.redact_secrets(_untracked_diff(cwd_res, new_files, max(max_diff * 2, 10000)))
        if new_diff:
            diff = (diff + ("\n" if diff else "") + new_diff)[:max_diff]
    if new_files and not stat:
        stat = "\n".join(f" {f} | new file" for f in new_files[:20])
    return {
        "method": "git",
        "created": created[:200],
        "modified": modified[:200],
        "deleted": deleted[:200],
        "files_changed": changed,
        "out_of_scope_files": oos,
        "diff_stat": redact.redact_secrets(stat),
        "diff_preview": redact.redact_secrets(diff)[:max_diff],
        "skipped_files": [],
        "notes": [],
    }


def _collect_git(cwd: Path, target_files: list[str] | None, max_diff: int, baseline: set[str] | None = None) -> tuple[list[str], list[str], str, str]:
    info = _collect_git_detailed(cwd, target_files, max_diff, baseline=baseline)
    return info["files_changed"], info["out_of_scope_files"], info["diff_stat"], info["diff_preview"]


def _kill_proc(proc: subprocess.Popen) -> None:
    safety.kill_proc_tree(proc)


def _match_fake_limit(model: str, text: str = "") -> dict | None:
    """Parse ORCH_FAKE_LIMIT / [FAKE_LIMIT=...] rules formatted as '<model>:<kind>[:retry_after=41]'."""
    specs: list[str] = []
    env_spec = os.environ.get("ORCH_FAKE_LIMIT", "").strip()
    if env_spec:
        specs.extend(s.strip() for s in env_spec.split(";") if s.strip())
    for m in _FAKE_LIMIT_RE.findall(text or ""):
        specs.extend(s.strip() for s in m.split(";") if s.strip())
    m_low = (model or "").strip().lower()
    for sp in specs:
        parts = [p.strip() for p in sp.split(":") if p.strip()]
        if len(parts) < 2:
            continue
        pat, kind = parts[0].lower(), parts[1].lower()
        if pat not in ("*", m_low) and pat not in m_low:
            continue
        meta: dict = {"kind": kind, "retry_after_sec": None}
        for kv in parts[2:]:
            if "=" in kv:
                k, v = kv.split("=", 1)
                if k.strip().lower() == "retry_after":
                    try:
                        meta["retry_after_sec"] = int(v.strip())
                    except ValueError:
                        pass
        return meta
    return None


def _fake_limit_error_text(model: str, lim: dict) -> tuple[str, str]:
    kind = lim.get("kind") or "rate_limit"
    ra = lim.get("retry_after_sec")
    if kind == "rate_limit":
        ra_txt = f" Please retry in {ra}s" if ra is not None else " Please retry in 41s"
        return "fail", f"[stderr] ! retrying (attempt 2): Rate limit exceeded for model {model} (limit: 15 requests per minute on Free Tier).{ra_txt}"
    if kind == "idle_timeout":
        return "timeout", f"Idle timeout: no worker output for 120s on {model}"
    if kind == "timeout":
        return "timeout", f"opencode run timed out after timeout on {model}"
    if kind == "auth":
        return "fail", f"[stderr] Error: 401 Unauthorized - invalid API key for {model}"
    if kind == "model_not_found":
        return "fail", f"[stderr] Error: model_not_found - {model} is no longer available"
    if kind == "overloaded":
        return "fail", f"[stderr] Error: 503 Service unavailable - {model} overloaded"
    return "fail", f"[stderr] Simulated {kind} failure on {model}"


def _poll_proc(
    proc: subprocess.Popen,
    hard_timeout: int,
    idle_timeout: int,
    cancel_event: threading.Event | None,
    abort_reason: list[str],
    last_activity_ref: list[float],
    lock: threading.Lock,
    logf=None,
    log_callback: Callable[[str], None] | None = None,
) -> tuple[str, str, bool]:
    """Monitor OpenCode subprocess against user cancel, fatal error, idle timeout, and hard timeout."""
    deadline = time.monotonic() + max(1, int(hard_timeout))
    idle_cap = int(idle_timeout or 0)
    while True:
        rc = proc.poll()
        if rc is not None:
            if abort_reason:
                return "fail", abort_reason[0], False
            return ("pass" if rc == 0 else "fail"), "", False
        if cancel_event and cancel_event.is_set():
            safety.kill_proc_tree(proc)
            msg = "\nSTOPPED BY USER\n"
            if logf is not None:
                with lock:
                    logf.write(msg)
                    logf.flush()
            if log_callback:
                log_callback(msg)
            return "stopped", "Cancelled by user", False
        if abort_reason:
            safety.kill_proc_tree(proc)
            msg = f"\nABORTED: {abort_reason[0]}\n"
            if logf is not None:
                with lock:
                    logf.write(msg)
                    logf.flush()
            if log_callback:
                log_callback(msg)
            return "fail", abort_reason[0], False
        now = time.monotonic()
        with lock:
            last_act = last_activity_ref[0]
        if idle_cap > 0 and (now - last_act) >= idle_cap:
            safety.kill_proc_tree(proc)
            err = f"Idle timeout: no worker output for {idle_cap}s"
            msg = f"\nIDLE TIMEOUT ({idle_cap}s)\n"
            if logf is not None:
                with lock:
                    logf.write(msg)
                    logf.flush()
            if log_callback:
                log_callback(msg)
            return "timeout", err, True
        if now >= deadline:
            safety.kill_proc_tree(proc)
            err = f"Timed out after {hard_timeout}s while still active"
            msg = "\nTIMEOUT\n"
            if logf is not None:
                with lock:
                    logf.write(msg)
                    logf.flush()
            if log_callback:
                log_callback(msg)
            return "timeout", err, False
        time.sleep(0.1)


def _parse_planner_spec_prompt(prompt: str) -> tuple[str, list[str], list[str]] | None:
    """Parse `(goal, workspace_files, attached_paths)` when prompt came from `StandaloneBrainAdapter.plan_prompt`."""
    if not prompt.startswith("Split this coding goal into ") or "\nGoal: " not in prompt:
        return None
    header, tail = prompt.split("\nGoal: ", 1)
    goal = tail.rsplit("\nOS: Windows.", 1)[0].strip() if "\nOS: Windows." in tail else tail.strip()
    files_section = header.split("Workspace files:\n", 1)[1] if "Workspace files:\n" in header else ""
    ctx_section = ""
    if "\nAttached context:\n" in files_section:
        files_section, ctx_section = files_section.split("\nAttached context:\n", 1)
    ws_files = [
        ln.strip()
        for ln in files_section.splitlines()
        if ln.strip() and ln.strip() != "(empty)"
    ]
    ctx_paths: list[str] = []
    for ln in ctx_section.splitlines():
        m = re.match(r"^---\s+(.+?)\s+---$", ln.strip())
        if m:
            cand = m.group(1).strip()
            if cand and cand not in ctx_paths:
                ctx_paths.append(cand)
    return goal, ws_files, ctx_paths


def fake_prompt_fn(
    prompt: str,
    cwd: str | Path = ".",
    model: str = "",
    timeout: int = 90,
    cancel_event: threading.Event | None = None,
    idle_timeout_sec: int = 120,
) -> str:
    """Deterministic `prompt_fn` double injected at `runner.run_prompt` when `ORCH_FAKE=1`."""
    if cancel_event and cancel_event.is_set():
        raise RuntimeError("Cancelled by user")
    if lim := _match_fake_limit(model, prompt):
        _, msg = _fake_limit_error_text(model, lim)
        raise RuntimeError(msg)
    if os.environ.get("ORCH_FAKE_PROMPT_FAIL") == "1":
        raise RuntimeError("Fake OpenCode prompt failure")
    if prompt.strip().startswith("Reply with OK"):
        return "OK"
    parsed = _parse_planner_spec_prompt(prompt)
    if parsed is not None:
        goal, ws_files, ctx_paths = parsed
    else:
        goal = prompt
        ws_files = ["app.py"]
        ctx_paths = []
    target_a = [ctx_paths[0]] if ctx_paths else [ws_files[0] if ws_files else "app.py"]
    target_b = [ctx_paths[1]] if len(ctx_paths) > 1 else ["tests/test_app.py"]
    return json.dumps([
        {
            "title": "Core Implementation",
            "role": "Core",
            "tier": "fast",
            "subtask": goal,
            "target_files": target_a,
            "verify_cmd": "python -m compileall -q .",
            "depends_on": [],
        },
        {
            "title": "Verification & Checks",
            "role": "Verifier",
            "tier": "fast",
            "subtask": f"Verify and test: {goal}",
            "target_files": target_b,
            "verify_cmd": "python -m compileall -q .",
            "depends_on": [0],
        },
    ])


def run_prompt(
    prompt: str,
    cwd: str,
    model: str,
    timeout: int = 90,
    cancel_event: threading.Event | None = None,
    idle_timeout_sec: int = 120,
) -> str:
    """Single shared `opencode run` prompt call path (returns stdout or raises)."""
    if cancel_event and cancel_event.is_set():
        raise RuntimeError("Cancelled by user")
    if os.environ.get("ORCH_FAKE") == "1":
        return fake_prompt_fn(
            prompt,
            cwd=cwd,
            model=model,
            timeout=timeout,
            cancel_event=cancel_event,
            idle_timeout_sec=idle_timeout_sec,
        )
    cfg = load_config()
    binary = shutil.which(cfg.get("opencode_bin", "opencode") or "opencode")
    if not binary or not model:
        raise RuntimeError(f"OpenCode CLI or model unavailable (bin={binary}, model={model})")
    attach_url = str(cfg.get("attach_url") or "").strip()
    cmd = _build_opencode_cmd(binary, model, attach_url, auto=False)
    cwd_res = Path(cwd).resolve()
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd_res),
        env=safety.restricted_opencode_env(cfg),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    safety.attach_to_job(proc)
    safety.register_pid(cwd_res, proc, task_id=f"prompt_{uuid.uuid4().hex[:6]}")
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    abort_reason: list[str] = []
    lock = threading.Lock()
    last_activity = [time.monotonic()]

    def _pump(stream, buf: list[str], is_err: bool = False) -> None:
        try:
            for line in stream:
                with lock:
                    last_activity[0] = time.monotonic()
                buf.append(line)
                clean = strip_ansi(line).strip()
                if (is_err or clean.startswith("Error:")) and clean and _FATAL_OUTPUT_RE.search(clean) and not abort_reason:
                    abort_reason.append(redact.redact_secrets(clean))
        except (OSError, ValueError):
            pass

    try:
        if proc.stdin:
            proc.stdin.write(prompt)
            proc.stdin.close()
        threads = [
            threading.Thread(target=_pump, args=(proc.stdout, out_chunks, False), daemon=True),
            threading.Thread(target=_pump, args=(proc.stderr, err_chunks, True), daemon=True),
        ]
        for t in threads:
            t.start()
        status, err_msg, _ = _poll_proc(
            proc,
            hard_timeout=timeout,
            idle_timeout=idle_timeout_sec,
            cancel_event=cancel_event,
            abort_reason=abort_reason,
            last_activity_ref=last_activity,
            lock=lock,
        )
        for t in threads:
            t.join(timeout=2)
    finally:
        safety.unregister_pid(cwd_res, proc.pid)
    if status == "stopped":
        raise RuntimeError("Cancelled by user")
    if status in ("fail", "timeout") and err_msg:
        raise RuntimeError(f"Model error: {err_msg}" if abort_reason else err_msg)
    stdout = "".join(out_chunks)
    stderr = "".join(err_chunks)
    if proc.returncode != 0 and not stdout.strip():
        raise RuntimeError(redact.redact_secrets(_tail(strip_ansi(stderr or "opencode run failed"), 10)))
    return stdout


def _run_fake_worker(
    task_spec: str,
    cwd_path: Path,
    model: str,
    target_files: list[str] | None,
    log_path: Path,
    log_callback: Callable[[str], None] | None,
    cancel_event: threading.Event | None,
    timeout: int,
    idle_timeout: int = 120,
    activity_callback: Callable[[float], None] | None = None,
    cb_errors: list[int] | None = None,
) -> tuple[str, str, bool]:
    delay_m = _FAKE_DELAY_RE.search(task_spec)
    delay = float(delay_m.group(1)) if delay_m else float(os.environ.get("ORCH_FAKE_DELAY", "0.06"))
    lines = [
        f"[fake-opencode] model={model} cwd={cwd_path}",
        f"[fake-opencode] task={task_spec.splitlines()[0][:120]}",
    ]
    cb_cnt = cb_errors if cb_errors is not None else [0]
    seen_cb_errs: set[str] = set()
    with log_path.open("w", encoding="utf-8", buffering=1) as logf:
        last_emit_wall = [time.time()]

        def emit(msg: str) -> None:
            safe = redact.redact_secrets(msg)
            logf.write(safe)
            logf.flush()
            last_emit_wall[0] = time.time()
            if activity_callback:
                try:
                    activity_callback(last_emit_wall[0])
                except Exception as exc:
                    _record_callback_error(exc, "activity", seen_cb_errs, cb_cnt)
            if log_callback:
                try:
                    log_callback(safe)
                except Exception as exc:
                    _record_callback_error(exc, "log", seen_cb_errs, cb_cnt)

        for ln in lines:
            emit(ln + "\n")

        # Write requested files up front when simulating timeout/hang so partial work capture can be verified cleanly
        is_hang = "[FAKE_HANG]" in task_spec or os.environ.get("ORCH_FAKE_HANG") == "1"
        is_stream_cap = "[FAKE_STREAM_PAST_CAP]" in task_spec or os.environ.get("ORCH_FAKE_STREAM") == "1"
        writes = _FAKE_WRITE_RE.findall(task_spec)

        def _apply_fake_writes() -> None:
            if writes:
                for rel, content in writes:
                    fp = (cwd_path / rel.strip()).resolve()
                    if fp.is_relative_to(cwd_path.resolve()):
                        fp.parent.mkdir(parents=True, exist_ok=True)
                        fp.write_text(content.replace("\\n", "\n") + "\n", encoding="utf-8")
                        emit(f"[fake-opencode] wrote {rel.strip()}\n")
            elif not is_hang:
                dest_rel = (target_files[0] if target_files else "fake_output.py").strip()
                if dest_rel.endswith("/") or (cwd_path / dest_rel).is_dir():
                    dest_rel = dest_rel.rstrip("/") + "/worker_out.py"
                fp = (cwd_path / dest_rel).resolve()
                if fp.is_relative_to(cwd_path.resolve()):
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    marker = re.sub(r"[^a-zA-Z0-9_]", "_", model)[:24] or "worker"
                    fp.write_text(f"# generated by {marker}\nRESULT = '{marker}'\n", encoding="utf-8")
                    emit(f"[fake-opencode] wrote {dest_rel}\n")

        if is_hang or is_stream_cap:
            _apply_fake_writes()

        if lim := _match_fake_limit(model, task_spec):
            st_kind, err_ln = _fake_limit_error_text(model, lim)
            emit(err_ln + "\n")
            emit(f"ABORTED: {err_ln}\n")
            return st_kind, err_ln, lim.get("kind") == "idle_timeout"

        start = time.monotonic()
        last_act = start
        next_stream = start + 0.15
        eff_wait = max(delay, float(timeout) + 2.0) if (is_hang or is_stream_cap) else delay
        step_i = 0
        while (time.monotonic() - start) < eff_wait:
            if cancel_event and cancel_event.is_set():
                emit("\nSTOPPED BY USER\n")
                return "stopped", "Cancelled by user", False
            now = time.monotonic()
            if is_stream_cap and now >= next_stream:
                step_i += 1
                emit(f"[fake-opencode] streaming progress step {step_i}\n")
                last_act = now
                next_stream = now + 0.15
            if idle_timeout > 0 and (now - last_act) >= idle_timeout:
                emit(f"\nIDLE TIMEOUT ({idle_timeout}s)\n")
                return "timeout", f"Idle timeout: no worker output for {idle_timeout}s", True
            if (now - start) >= timeout:
                emit("\nTIMEOUT\n")
                return "timeout", f"Timed out after {timeout}s while still active", False
            time.sleep(0.025)

        if "[FAKE_FAIL]" in task_spec or os.environ.get("ORCH_FAKE_FAIL") == "1":
            emit("[fake-opencode] simulated worker failure\n")
            return "fail", "simulated worker failure", False

        if not (is_hang or is_stream_cap):
            _apply_fake_writes()

        for oos_m in _FAKE_OOS_RE.findall(task_spec):
            fp = (cwd_path / oos_m.strip()).resolve()
            if fp.is_relative_to(cwd_path.resolve()):
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text("# out of scope write\n", encoding="utf-8")
                emit(f"[fake-opencode] touched oos {oos_m.strip()}\n")

        emit("[fake-opencode] done\n")
    return "pass", "", False


def run_worker(
    task_spec: str,
    cwd: str,
    tier: str = "fast",
    target_files: list[str] | None = None,
    verify_cmd: str = "",
    task_id: str | None = None,
    model_override: str | None = None,
    log_callback: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    skip_verify: bool = False,
    log_root: str | Path | None = None,
    timeout_sec: int | None = None,
    idle_timeout_sec: int | None = None,
    activity_callback: Callable[[float], None] | None = None,
    context: safety.WorkerContext | dict | None = None,
) -> dict:
    """Run an OpenCode CLI worker in cwd, capture scoped git diff, and run verify_cmd."""
    ctx = safety.resolve_worker_context(context)
    approved_verify_cmds = ctx.get("approved_verify_cmds") or []
    run_id = ctx.get("run_id") or ""
    agent_id = ctx.get("agent_id") or ""
    context_paths = ctx.get("context_paths") or []
    context_block = ctx.get("context_block") or ""
    cfg = load_config()
    task_id = task_id or uuid.uuid4().hex[:8]
    cwd_path = Path(cwd).resolve()
    raw_model = (model_override or "").strip()
    if raw_model and raw_model.lower() != "auto":
        model = raw_model
    else:
        model = cfg.get("tiers", {}).get(tier, "") or cfg.get("tiers", {}).get("fast", "")
    opencode_bin = shutil.which(cfg.get("opencode_bin", "opencode"))
    start = time.monotonic()
    cb_errors = [0]

    def receipt(
        status: str,
        changed=None,
        oos=None,
        stat="",
        diff="",
        v_code=None,
        v_err="",
        log_file="",
        idle_timed_out: bool = False,
        t_limit: int = 0,
        idle_limit: int = 0,
        *,
        method: str = "",
        created=None,
        modified=None,
        deleted=None,
        skipped_files=None,
        notes=None,
    ) -> dict:
        deg_list: list[dict] = []
        if rw := redact.redaction_degraded_warning():
            deg_list.append({"source": "redact", "message": rw})
        if int(cb_errors[0]) > 0:
            deg_list.append({"source": "worker_callback", "message": f"{int(cb_errors[0])} worker callback error(s)"})
        deg_items, deg_count = redact.merge_degraded_items([], deg_list)
        return {
            "task_id": task_id,
            "tier": tier,
            "model_used": model,
            "status": status,
            "duration_sec": round(time.monotonic() - start, 2),
            "method": method,
            "created": created or [],
            "modified": modified or [],
            "deleted": deleted or [],
            "files_changed": changed or [],
            "out_of_scope_files": oos or [],
            "diff_stat": redact.redact_secrets(stat),
            "diff_preview": redact.redact_secrets(diff),
            "skipped_files": [redact.redact_secrets(s) for s in (skipped_files or [])],
            "notes": [redact.redact_secrets(n) for n in (notes or [])],
            "verify_exit_code": v_code,
            "verify_error_tail": redact.redact_secrets(v_err),
            "log_path": log_file,
            "idle_timed_out": idle_timed_out,
            "timeout_limit": t_limit,
            "idle_limit": idle_limit,
            "callback_errors": int(cb_errors[0]),
            "degraded": deg_items,
            "degraded_count": deg_count,
        }

    if not cwd_path.is_dir():
        return receipt("error", v_err=f"Directory not found: {cwd_path}")
    home_dir = _safe_home_dir()
    if home_dir is not None and cwd_path == home_dir:
        return receipt("error", v_err=f"Refusing to run worker in user home directory ({cwd_path}); choose a project subfolder.")
    log_base = Path(log_root).resolve() if log_root else cwd_path
    log_path = log_base / ".agent-orch" / "logs" / f"{task_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    is_fake = os.environ.get("ORCH_FAKE") == "1"

    if not is_fake and (not opencode_bin or not model):
        msg = f"Invalid setup: bin={opencode_bin}, model={model}\n"
        log_path.write_text(msg, encoding="utf-8")
        if log_callback:
            log_callback(msg)
        return receipt("error", v_err=msg.strip(), log_file=str(log_path))

    import sandbox
    git_bin = shutil.which("git")
    safe_root = _safe_git_toplevel(git_bin, cwd_path) if git_bin else None
    if safe_root is not None:
        receipt_method = "git"
        baseline = snapshot_git_status(cwd_path)
        base_manifest = None
    else:
        receipt_method = "manifest"
        baseline = None
        base_manifest = sandbox.capture_manifest(cwd_path)
    tier_map = cfg.get("timeouts") if isinstance(cfg.get("timeouts"), dict) else {}
    cfg_t = tier_map.get(tier, cfg.get("timeout_sec", 240))
    timeout = max(3, int(timeout_sec if (timeout_sec is not None and int(timeout_sec) > 0) else cfg_t))
    idle_cap = max(0, int(idle_timeout_sec if idle_timeout_sec is not None else cfg.get("idle_timeout_sec", 120)))
    fatal_err = ""
    idle_timed_out = False

    if is_fake:
        status, fatal_err, idle_timed_out = _run_fake_worker(
            task_spec,
            cwd_path,
            model or "fake/model",
            target_files,
            log_path,
            log_callback,
            cancel_event,
            timeout,
            idle_timeout=idle_cap,
            activity_callback=activity_callback,
            cb_errors=cb_errors,
        )
    else:
        attach_url = str(cfg.get("attach_url", "")).strip()
        cmd = _build_opencode_cmd(opencode_bin, model, attach_url, auto=True)

        lock = threading.Lock()
        abort_reason: list[str] = []
        last_activity = [time.monotonic()]
        seen_cb_errs: set[str] = set()
        with log_path.open("w", encoding="utf-8", buffering=1) as logf:
            def pump(stream, prefix=""):
                try:
                    for line in stream:
                        clean = redact.redact_secrets(strip_ansi(prefix + line))
                        if (prefix or clean.strip().startswith("Error:")) and _FATAL_OUTPUT_RE.search(clean) and not abort_reason:
                            abort_reason.append(clean.strip())
                        with lock:
                            last_activity[0] = time.monotonic()
                            logf.write(clean)
                            logf.flush()
                        if activity_callback:
                            try:
                                activity_callback(time.time())
                            except Exception as exc:
                                _record_callback_error(exc, "activity", seen_cb_errs, cb_errors)
                        if log_callback:
                            try:
                                log_callback(clean)
                            except Exception as exc:
                                _record_callback_error(exc, "log", seen_cb_errs, cb_errors)
                except (OSError, ValueError):
                    pass

            with safety.opencode_worker_permissions(cwd_path, cfg, state_root=log_base):
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd_path,
                    env=safety.restricted_opencode_env(cfg),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    shell=False,
                )
                safety.attach_to_job(proc)
                safety.register_pid(log_base, proc, task_id=task_id, agent_id=agent_id, run_id=run_id)
                if proc.stdin:
                    proc.stdin.write(_build_prompt(task_spec, target_files, context_paths=context_paths, context_block=context_block))
                    proc.stdin.close()
                threads = [
                    threading.Thread(target=pump, args=(proc.stdout, ""), daemon=True),
                    threading.Thread(target=pump, args=(proc.stderr, "[stderr] "), daemon=True),
                ]
                for t in threads:
                    t.start()

                try:
                    status, fatal_err, idle_timed_out = _poll_proc(
                        proc,
                        hard_timeout=timeout,
                        idle_timeout=idle_cap,
                        cancel_event=cancel_event,
                        abort_reason=abort_reason,
                        last_activity_ref=last_activity,
                        lock=lock,
                        logf=logf,
                        log_callback=log_callback,
                    )
                finally:
                    safety.unregister_pid(log_base, proc.pid)
                for t in threads:
                    t.join(timeout=2)

    max_diff_chars = int(cfg.get("max_diff_chars", 5000))
    if receipt_method == "git":
        c_info = _collect_git_detailed(cwd_path, target_files, max_diff_chars, baseline=baseline)
    else:
        after_manifest = sandbox.capture_manifest(cwd_path)
        c_info = sandbox.diff_manifests(
            base_manifest or {},
            after_manifest,
            target_files=target_files,
            max_diff=max_diff_chars,
            is_path_allowed=_is_path_allowed,
        )
        if home_dir is not None and (home_dir / ".git").exists() and cwd_path.is_relative_to(home_dir):
            c_info["notes"] = list(c_info.get("notes") or []) + [
                "Manifest diff used: project has no standalone .git and ancestor home .git is ignored."
            ]

    changed = c_info["files_changed"]
    oos = c_info["out_of_scope_files"]
    stat = c_info["diff_stat"]
    diff = c_info["diff_preview"]
    v_code, v_err = None, ""
    if not skip_verify and status == "pass" and verify_cmd.strip():
        v_code, v_out = safety.run_safe_verify(
            verify_cmd,
            cwd_path,
            approved_cmds=approved_verify_cmds,
            extra_allowlist=cfg.get("verify_allowlist"),
            timeout=60,
            env=safety.restricted_verify_env(cfg),
            log_root=log_base,
            agent_id=agent_id,
            run_id=run_id,
        )
        if v_code != 0:
            status, v_err = "fail", _tail(strip_ansi(v_out), 40)
    if fatal_err and not v_err:
        v_err = redact.redact_secrets(fatal_err)
    return receipt(
        status,
        changed,
        oos,
        stat,
        diff,
        v_code,
        v_err,
        str(log_path),
        idle_timed_out=idle_timed_out,
        t_limit=timeout,
        idle_limit=idle_cap,
        method=c_info.get("method") or receipt_method,
        created=c_info.get("created"),
        modified=c_info.get("modified"),
        deleted=c_info.get("deleted"),
        skipped_files=c_info.get("skipped_files"),
        notes=c_info.get("notes"),
    )


def read_task_log(cwd: str, task_id: str, tail_lines: int = 80) -> str:
    """Read the last tail_lines lines from a worker task log."""
    log_path = Path(cwd).resolve() / ".agent-orch" / "logs" / f"{task_id}.log"
    if not log_path.is_file():
        return f"Log not found: {log_path}"
    raw = log_path.read_text(encoding="utf-8", errors="replace")
    return redact.redact_secrets(_tail(strip_ansi(raw), tail_lines))

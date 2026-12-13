"""OpenCode CLI worker runner with streaming logs, scoped git diff, fake mode, and verification."""

import json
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
_FATAL_OUTPUT_RE = re.compile(
    r"(rate limit exceeded|quota exceeded|resource_exhausted|is no longer available|please retry in \d+[hm])",
    re.I,
)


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


def load_config() -> dict:
    """Load orchestrator configuration relative to runner.py."""
    return yaml.safe_load((Path(__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))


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


def _safe_git_toplevel(git_bin: str, cwd: Path) -> Path | None:
    cwd_res = cwd.resolve()
    if (cwd_res / ".git").exists():
        return cwd_res
    p = _git_cmd(git_bin, ["rev-parse", "--show-toplevel"], cwd_res)
    top_raw = p.stdout.strip()
    if p.returncode != 0 or not top_raw:
        return None
    top_path = Path(top_raw).resolve()
    if top_path != cwd_res:
        import tempfile
        home = Path.home().resolve()
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if top_path == home or tmp_root.is_relative_to(top_path):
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


def _collect_git(cwd: Path, target_files: list[str] | None, max_diff: int, baseline: set[str] | None = None) -> tuple[list[str], list[str], str, str]:
    git_bin = shutil.which("git")
    if not git_bin:
        return [], [], "", ""
    cwd_res = cwd.resolve()
    top_path = _safe_git_toplevel(git_bin, cwd_res)
    if not top_path:
        return [], [], "", ""
    prefix = f"{cwd_res.relative_to(top_path).as_posix()}/" if cwd_res != top_path and cwd_res.is_relative_to(top_path) else ""
    cmd = ["-c", "core.quotepath=false", "status", "--porcelain", "-uall", "--", ".", *_GIT_EXCLUDES]
    untracked: list[str] = []
    changed: list[str] = []
    for line in _git_cmd(git_bin, cmd, cwd_res).stdout.splitlines():
        if len(line) <= 3:
            continue
        rel = Path(line[3:].split(" -> ")[-1].strip().strip('"')).as_posix().removeprefix(prefix)
        if any(seg in SKIP_DIRS or seg.endswith(".egg-info") for seg in Path(rel).parts) or rel.endswith(".pyc"):
            continue
        changed.append(rel)
        if line.startswith("??"):
            untracked.append(rel)

    if baseline is not None:
        changed = [f for f in changed if f not in baseline]

    changed = changed[:200]
    allowed = {Path(p).as_posix() for p in (target_files or []) if p}
    oos = [f for f in changed if allowed and not _is_path_allowed(f, allowed)]

    if not changed:
        return [], [], "", ""

    untracked_set = set(untracked)
    tracked_changed = [f for f in changed if f not in untracked_set]
    stat = ""
    diff = ""
    if tracked_changed:
        stat = _git_cmd(git_bin, ["diff", "--stat", "--", *tracked_changed], cwd_res).stdout.strip()
        diff = _git_cmd(git_bin, ["diff", "--", *tracked_changed], cwd_res).stdout[:max_diff]

    new_files = [f for f in changed if f in untracked_set]
    if new_files and len(diff) < max_diff:
        new_diff = _untracked_diff(cwd_res, new_files, max_diff - len(diff))
        if new_diff:
            diff = (diff + ("\n" if diff else "") + new_diff)[:max_diff]
    if new_files and not stat:
        stat = "\n".join(f" {f} | new file" for f in new_files[:20])
    return changed, oos, redact.redact_secrets(stat), redact.redact_secrets(diff)[:max_diff]


def _kill_proc(proc: subprocess.Popen) -> None:
    safety.kill_proc_tree(proc)


def run_prompt(
    prompt: str,
    cwd: str,
    model: str,
    timeout: int = 90,
    cancel_event: threading.Event | None = None,
) -> str:
    """Single shared `opencode run` prompt call path (returns stdout or raises)."""
    if cancel_event and cancel_event.is_set():
        raise RuntimeError("Cancelled by user")
    if os.environ.get("ORCH_FAKE") == "1":
        if os.environ.get("ORCH_FAKE_PROMPT_FAIL") == "1":
            raise RuntimeError("Fake OpenCode prompt failure")
        return json.dumps([
            {
                "title": "Core Implementation",
                "role": "Core",
                "subtask": f"Implement primary changes for: {prompt}",
                "target_files": ["app.py"],
                "verify_cmd": "python -m compileall -q .",
                "depends_on": [],
            },
            {
                "title": "Verification & Tests",
                "role": "Verifier",
                "subtask": f"Verify changes for: {prompt}",
                "target_files": ["tests/test_app.py"],
                "verify_cmd": "python -m compileall -q .",
                "depends_on": [0],
            },
        ])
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

    def _pump(stream, buf: list[str], is_err: bool = False) -> None:
        try:
            for line in stream:
                buf.append(line)
                clean = strip_ansi(line).strip()
                if is_err and clean and _FATAL_OUTPUT_RE.search(clean) and not abort_reason:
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
        deadline = time.monotonic() + timeout
        while proc.poll() is None:
            if cancel_event and cancel_event.is_set():
                safety.kill_proc_tree(proc)
                raise RuntimeError("Cancelled by user")
            if abort_reason:
                safety.kill_proc_tree(proc)
                raise RuntimeError(f"Model error: {abort_reason[0]}")
            if time.monotonic() >= deadline:
                safety.kill_proc_tree(proc)
                raise RuntimeError(f"opencode run timed out after {timeout}s")
            time.sleep(0.1)
        for t in threads:
            t.join(timeout=2)
    finally:
        safety.unregister_pid(cwd_res, proc.pid)
    if abort_reason:
        raise RuntimeError(f"Model error: {abort_reason[0]}")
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
) -> str:
    delay_m = _FAKE_DELAY_RE.search(task_spec)
    delay = float(delay_m.group(1)) if delay_m else float(os.environ.get("ORCH_FAKE_DELAY", "0.06"))
    lines = [
        f"[fake-opencode] model={model} cwd={cwd_path}",
        f"[fake-opencode] task={task_spec.splitlines()[0][:120]}",
    ]
    with log_path.open("w", encoding="utf-8", buffering=1) as logf:
        def emit(msg: str) -> None:
            safe = redact.redact_secrets(msg)
            logf.write(safe)
            logf.flush()
            if log_callback:
                try:
                    log_callback(safe)
                except Exception:
                    pass

        for ln in lines:
            emit(ln + "\n")

        start = time.monotonic()
        while (time.monotonic() - start) < delay:
            if cancel_event and cancel_event.is_set():
                emit("\nSTOPPED BY USER\n")
                return "stopped"
            if (time.monotonic() - start) >= timeout:
                emit("\nTIMEOUT\n")
                return "timeout"
            time.sleep(0.025)

        if "[FAKE_FAIL]" in task_spec or os.environ.get("ORCH_FAKE_FAIL") == "1":
            emit("[fake-opencode] simulated worker failure\n")
            return "fail"

        writes = _FAKE_WRITE_RE.findall(task_spec)
        if writes:
            for rel, content in writes:
                fp = (cwd_path / rel.strip()).resolve()
                if fp.is_relative_to(cwd_path.resolve()):
                    fp.parent.mkdir(parents=True, exist_ok=True)
                    fp.write_text(content.replace("\\n", "\n") + "\n", encoding="utf-8")
                    emit(f"[fake-opencode] wrote {rel.strip()}\n")
        else:
            dest_rel = (target_files[0] if target_files else "fake_output.py").strip()
            if dest_rel.endswith("/") or (cwd_path / dest_rel).is_dir():
                dest_rel = dest_rel.rstrip("/") + "/worker_out.py"
            fp = (cwd_path / dest_rel).resolve()
            if fp.is_relative_to(cwd_path.resolve()):
                fp.parent.mkdir(parents=True, exist_ok=True)
                marker = re.sub(r"[^a-zA-Z0-9_]", "_", model)[:24] or "worker"
                fp.write_text(f"# generated by {marker}\nRESULT = '{marker}'\n", encoding="utf-8")
                emit(f"[fake-opencode] wrote {dest_rel}\n")

        for oos_m in _FAKE_OOS_RE.findall(task_spec):
            fp = (cwd_path / oos_m.strip()).resolve()
            if fp.is_relative_to(cwd_path.resolve()):
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_text("# out of scope write\n", encoding="utf-8")
                emit(f"[fake-opencode] touched oos {oos_m.strip()}\n")

        emit("[fake-opencode] done\n")
    return "pass"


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
) -> dict:
    """Run an OpenCode CLI worker in cwd, capture scoped git diff, and run verify_cmd."""
    ctx = safety.get_worker_context()
    approved_verify_cmds = ctx.get("approved_verify_cmds")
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

    def receipt(status: str, changed=None, oos=None, stat="", diff="", v_code=None, v_err="", log_file="") -> dict:
        return {
            "task_id": task_id,
            "tier": tier,
            "model_used": model,
            "status": status,
            "duration_sec": round(time.monotonic() - start, 2),
            "files_changed": changed or [],
            "out_of_scope_files": oos or [],
            "diff_stat": redact.redact_secrets(stat),
            "diff_preview": redact.redact_secrets(diff),
            "verify_exit_code": v_code,
            "verify_error_tail": redact.redact_secrets(v_err),
            "log_path": log_file,
        }

    if not cwd_path.is_dir():
        return receipt("error", v_err=f"Directory not found: {cwd_path}")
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

    baseline = snapshot_git_status(cwd_path)
    timeout = int(cfg.get("timeout_sec", 180))
    fatal_err = ""

    if is_fake:
        status = _run_fake_worker(task_spec, cwd_path, model or "fake/model", target_files, log_path, log_callback, cancel_event, timeout)
    else:
        attach_url = str(cfg.get("attach_url", "")).strip()
        cmd = _build_opencode_cmd(opencode_bin, model, attach_url, auto=True)

        lock = threading.Lock()
        abort_reason: list[str] = []
        with log_path.open("w", encoding="utf-8", buffering=1) as logf:
            def pump(stream, prefix=""):
                try:
                    for line in stream:
                        clean = redact.redact_secrets(strip_ansi(prefix + line))
                        if prefix and _FATAL_OUTPUT_RE.search(clean) and not abort_reason:
                            abort_reason.append(clean.strip())
                        with lock:
                            logf.write(clean)
                            logf.flush()
                        if log_callback:
                            try:
                                log_callback(clean)
                            except Exception:
                                pass
                except (OSError, ValueError):
                    pass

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

            deadline = time.monotonic() + timeout
            status = "fail"
            fatal_err = ""
            try:
                while True:
                    rc = proc.poll()
                    if rc is not None:
                        status = "fail" if abort_reason else ("pass" if rc == 0 else "fail")
                        break
                    if abort_reason:
                        status = "fail"
                        fatal_err = abort_reason[0]
                        _kill_proc(proc)
                        with lock:
                            logf.write(f"\nABORTED: {fatal_err}\n")
                            logf.flush()
                        if log_callback:
                            log_callback(f"\nABORTED: {fatal_err}\n")
                        break
                    if cancel_event and cancel_event.is_set():
                        status = "stopped"
                        _kill_proc(proc)
                        with lock:
                            logf.write("\nSTOPPED BY USER\n")
                            logf.flush()
                        if log_callback:
                            log_callback("\nSTOPPED BY USER\n")
                        break
                    if time.monotonic() >= deadline:
                        status = "timeout"
                        _kill_proc(proc)
                        with lock:
                            logf.write("\nTIMEOUT\n")
                            logf.flush()
                        if log_callback:
                            log_callback("\nTIMEOUT\n")
                        break
                    time.sleep(0.2)
            finally:
                safety.unregister_pid(log_base, proc.pid)
            for t in threads:
                t.join(timeout=2)

    changed, oos, stat, diff = _collect_git(cwd_path, target_files, int(cfg.get("max_diff_chars", 5000)), baseline=baseline)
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
    return receipt(status, changed, oos, stat, diff, v_code, v_err, str(log_path))


def read_task_log(cwd: str, task_id: str, tail_lines: int = 80) -> str:
    """Read the last tail_lines lines from a worker task log."""
    log_path = Path(cwd).resolve() / ".agent-orch" / "logs" / f"{task_id}.log"
    if not log_path.is_file():
        return f"Log not found: {log_path}"
    raw = log_path.read_text(encoding="utf-8", errors="replace")
    return redact.redact_secrets(_tail(strip_ansi(raw), tail_lines))

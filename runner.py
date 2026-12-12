"""OpenCode CLI worker runner with streaming logs, cancellation, git scope, and verification."""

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

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x1b\][^\x07]*\x07")
SKIP_DIRS = (".agent-orch", ".venv", "__pycache__", "node_modules", ".pytest_cache")


def load_config() -> dict:
    """Load orchestrator configuration relative to runner.py."""
    return yaml.safe_load((Path(__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8"))


def strip_ansi(text: str) -> str:
    """Remove ANSI terminal escape sequences for clean UI and prompt rendering."""
    return ANSI_RE.sub("", text or "")


def _tail(text: str | bytes | None, n: int) -> str:
    text = text.decode("utf-8", errors="replace") if isinstance(text, bytes) else (text or "")
    return "\n".join(text.splitlines()[-n:]) if n > 0 else ""


def _build_prompt(task_spec: str, target_files: list[str] | None) -> str:
    scope = f"Modify ONLY: {', '.join(target_files)}." if target_files else "Modify only the minimal files needed."
    os_hint = "Windows (use Windows-compatible commands; never use grep, test -f, or /tmp)." if os.name == "nt" else "POSIX shell."
    return (
        f"Task: {task_spec}\n\nConstraints:\n- {scope}\n- Environment: {os_hint}\n"
        "- Do not make unrelated edits or refactors.\n- Complete runnable code only; no TODOs or placeholders."
    )


def snapshot_git_status(cwd: Path) -> set[str]:
    """Capture currently dirty/untracked relative paths before launching a worker."""
    git_bin = shutil.which("git")
    if not git_bin or not cwd.is_dir():
        return set()
    p = subprocess.run([git_bin, "rev-parse", "--show-toplevel"], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    top_raw = p.stdout.strip()
    if not top_raw:
        return set()
    top_path = Path(top_raw).resolve()
    prefix = f"{cwd.relative_to(top_path).as_posix()}/" if cwd != top_path and cwd.is_relative_to(top_path) else ""
    cmd = [git_bin, "-c", "core.quotepath=false", "status", "--porcelain", "-uall", "--", ".", *[f":(exclude){s}" for s in SKIP_DIRS]]
    st = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    out: set[str] = set()
    for line in st.stdout.splitlines():
        if len(line) > 3:
            rel = Path(line[3:].split(" -> ")[-1].strip().strip('"')).as_posix().removeprefix(prefix)
            if not any(rel == s or rel.startswith(f"{s}/") for s in SKIP_DIRS) and ".egg-info/" not in rel:
                out.add(rel)
    return out


def _untracked_diff(cwd: Path, files: list[str], budget: int) -> str:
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
    _git = lambda a: subprocess.run([git_bin, *a], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    top_raw = _git(["rev-parse", "--show-toplevel"]).stdout.strip()
    if not top_raw:
        return [], [], "", ""
    top_path = Path(top_raw).resolve()
    prefix = f"{cwd.relative_to(top_path).as_posix()}/" if cwd != top_path and cwd.is_relative_to(top_path) else ""
    cmd = ["-c", "core.quotepath=false", "status", "--porcelain", "-uall", "--", ".", *[f":(exclude){s}" for s in SKIP_DIRS]]
    untracked: list[str] = []
    changed: list[str] = []
    for line in _git(cmd).stdout.splitlines():
        if len(line) <= 3:
            continue
        rel = Path(line[3:].split(" -> ")[-1].strip().strip('"')).as_posix().removeprefix(prefix)
        if any(rel == s or rel.startswith(f"{s}/") for s in SKIP_DIRS) or ".egg-info/" in rel:
            continue
        changed.append(rel)
        if line.startswith("??"):
            untracked.append(rel)
    if baseline:
        delta = [f for f in changed if f not in baseline]
        if delta:
            changed = delta
    changed = changed[:200]
    allowed = {Path(p).as_posix() for p in (target_files or []) if p}
    oos = [f for f in changed if allowed and f not in allowed]
    stat = _git(["diff", "--stat", "--", "."]).stdout.strip()
    diff = _git(["diff", "--", "."]).stdout[:max_diff]
    if len(diff) < max_diff and untracked:
        new_diff = _untracked_diff(cwd, [f for f in untracked if f in changed], max_diff - len(diff))
        if new_diff:
            diff = (diff + ("\n" if diff else "") + new_diff)[:max_diff]
    return changed, oos, stat, diff


def _kill_proc(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        pass
    for stream in (proc.stdout, proc.stderr):
        try:
            if stream and not stream.closed:
                stream.close()
        except (OSError, ValueError):
            pass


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
) -> dict:
    """Run an OpenCode CLI worker in cwd, capture git diff, and run verify_cmd."""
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
            "task_id": task_id, "tier": tier, "model_used": model, "status": status,
            "duration_sec": round(time.monotonic() - start, 2), "files_changed": changed or [],
            "out_of_scope_files": oos or [], "diff_stat": stat, "diff_preview": diff,
            "verify_exit_code": v_code, "verify_error_tail": v_err, "log_path": log_file,
        }

    if not cwd_path.is_dir():
        return receipt("error", v_err=f"Directory not found: {cwd_path}")
    log_path = cwd_path / ".agent-orch" / "logs" / f"{task_id}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if not opencode_bin or not model:
        msg = f"Invalid setup: bin={opencode_bin}, model={model}\n"
        log_path.write_text(msg, encoding="utf-8")
        if log_callback:
            log_callback(msg)
        return receipt("error", v_err=msg.strip(), log_file=str(log_path))

    baseline = snapshot_git_status(cwd_path)
    cmd = [opencode_bin, "run", "-m", model, "--auto", "--archived"]
    if attach_url := str(cfg.get("attach_url", "")).strip():
        cmd.extend(["--server", attach_url])

    lock = threading.Lock()
    with log_path.open("w", encoding="utf-8", buffering=1) as logf:
        def pump(stream, prefix=""):
            try:
                for line in stream:
                    clean = strip_ansi(prefix + line)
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

        proc = subprocess.Popen(cmd, cwd=cwd_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
        if proc.stdin:
            proc.stdin.write(_build_prompt(task_spec, target_files))
            proc.stdin.close()
        threads = [
            threading.Thread(target=pump, args=(proc.stdout, ""), daemon=True),
            threading.Thread(target=pump, args=(proc.stderr, "[stderr] "), daemon=True),
        ]
        for t in threads:
            t.start()

        timeout = int(cfg.get("timeout_sec", 180))
        deadline = time.monotonic() + timeout
        status = "fail"
        while True:
            rc = proc.poll()
            if rc is not None:
                status = "pass" if rc == 0 else "fail"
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
        for t in threads:
            t.join(timeout=2)

    changed, oos, stat, diff = _collect_git(cwd_path, target_files, int(cfg.get("max_diff_chars", 5000)), baseline=baseline)
    v_code, v_err = None, ""
    if not skip_verify and status == "pass" and verify_cmd.strip():
        try:
            v_proc = subprocess.run(verify_cmd, cwd=cwd_path, shell=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
            v_code = v_proc.returncode
            if v_code != 0:
                status, v_err = "fail", _tail(strip_ansi(f"{v_proc.stdout}\n{v_proc.stderr}".strip()), 40)
        except subprocess.TimeoutExpired as exc:
            status, v_code = "fail", -1
            out = [x.decode("utf-8", "replace") if isinstance(x, bytes) else (x or "") for x in (exc.stdout, exc.stderr)]
            v_err = _tail("Verify timed out (60s)\n" + strip_ansi("\n".join(out)), 40)
    return receipt(status, changed, oos, stat, diff, v_code, v_err, str(log_path))


def read_task_log(cwd: str, task_id: str, tail_lines: int = 80) -> str:
    """Read the last tail_lines lines from a worker task log."""
    log_path = Path(cwd).resolve() / ".agent-orch" / "logs" / f"{task_id}.log"
    if not log_path.is_file():
        return f"Log not found: {log_path}"
    raw = log_path.read_text(encoding="utf-8", errors="replace")
    return _tail(strip_ansi(raw), tail_lines)

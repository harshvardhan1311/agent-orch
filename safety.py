"""Safety guards: verify_cmd allow-list (shell=False), restricted env, PID persistence/Job Object, and instance lock."""

import base64
from contextlib import contextmanager
import ctypes
import ctypes.wintypes as wintypes
from enum import StrEnum
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import uuid

import fs_utils
import redact

_SHELL_META_RE = re.compile(r"([&|><;`^%()]|\$\()")
_PID_LOCK = threading.Lock()
_LOCK_HANDLE_LOCK = threading.Lock()
_HELD_LOCKS: dict[Path, dict] = {}
_JOB_LOCK = threading.Lock()
_JOB_HANDLE = None
_WORKER_CTX = threading.local()


def _atomic_replace(tmp: Path, fp: Path) -> None:
    """Replace target file with brief retry on transient Windows file-lock errors."""
    for attempt in range(4):
        try:
            tmp.replace(fp)
            return
        except PermissionError:
            if attempt >= 3:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
            time.sleep(0.03 * (attempt + 1))


class worker_context:
    """Explicit or thread-local context passing approved verify commands and run metadata into run_worker."""

    def __init__(
        self,
        approved_verify_cmds: list[str] | set[str] | None = None,
        run_id: str = "",
        agent_id: str = "",
        context_block: str = "",
        context_paths: list[str] | None = None,
    ) -> None:
        self.approved_verify_cmds = list(approved_verify_cmds or [])
        self.run_id = run_id
        self.agent_id = agent_id
        self.context_block = context_block
        self.context_paths = list(context_paths or [])
        self._prev = None

    def to_dict(self) -> dict:
        return {
            "approved_verify_cmds": list(self.approved_verify_cmds),
            "run_id": self.run_id,
            "agent_id": self.agent_id,
            "context_block": self.context_block,
            "context_paths": list(self.context_paths),
        }

    def __enter__(self):
        self._prev = getattr(_WORKER_CTX, "data", None)
        _WORKER_CTX.data = self.to_dict()
        return self

    def __exit__(self, *args):
        _WORKER_CTX.data = self._prev


WorkerContext = worker_context


def get_worker_context() -> dict:
    return dict(getattr(_WORKER_CTX, "data", None) or {})


def resolve_worker_context(context: worker_context | dict | None = None) -> dict:
    """Resolve explicit WorkerContext or fail-closed thread-local/empty fallback."""
    if isinstance(context, worker_context):
        out = context.to_dict()
        out["explicit"] = True
        return out
    if isinstance(context, dict):
        return {
            "approved_verify_cmds": list(context.get("approved_verify_cmds") or []),
            "run_id": str(context.get("run_id") or ""),
            "agent_id": str(context.get("agent_id") or ""),
            "context_block": str(context.get("context_block") or ""),
            "context_paths": list(context.get("context_paths") or []),
            "explicit": True,
        }
    tl = get_worker_context()
    if tl:
        return {
            "approved_verify_cmds": list(tl.get("approved_verify_cmds") or []),
            "run_id": str(tl.get("run_id") or ""),
            "agent_id": str(tl.get("agent_id") or ""),
            "context_block": str(tl.get("context_block") or ""),
            "context_paths": list(tl.get("context_paths") or []),
            "explicit": False,
        }
    # Missing context fails closed: zero approved custom commands.
    return {
        "approved_verify_cmds": [],
        "run_id": "",
        "agent_id": "",
        "context_block": "",
        "context_paths": [],
        "explicit": False,
    }


class RunState(StrEnum):
    IDLE = "Idle"
    CLARIFYING = "Clarifying"
    PLANNING = "Planning"
    RUNNING = "Running"
    COMPARING = "Comparing"
    NEEDS_ATTENTION = "Needs attention"
    DONE = "Done"
    ERROR = "Error"


class AgentStatus(StrEnum):
    IDLE = "idle"
    PENDING = "pending"
    RUNNING = "running"
    RETRYING = "retrying"
    PASS = "pass"
    FAIL = "fail"
    TIMEOUT = "timeout"
    IDLE_TIMEOUT = "idle_timeout"
    BLOCKED = "blocked"
    STOPPED = "stopped"
    ERROR = "error"


class CompOverall(StrEnum):
    PASS = "PASS"
    NEEDS_ATTENTION = "NEEDS ATTENTION"
    FAIL = "FAIL"
    ERROR = "ERROR"


_RUN_STATE_ALIASES = {s.value.lower(): s for s in RunState}
_RUN_STATE_ALIASES["needs_attention"] = RunState.NEEDS_ATTENTION
_AGENT_STATUS_ALIASES = {s.value.lower(): s for s in AgentStatus}
_COMP_OVERALL_ALIASES = {s.value.lower(): s for s in CompOverall}
_COMP_OVERALL_ALIASES["needs_attention"] = CompOverall.NEEDS_ATTENTION


def normalize_run_state(val: object, default: RunState = RunState.IDLE) -> RunState:
    if isinstance(val, RunState):
        return val
    key = str(val or "").strip().lower()
    return _RUN_STATE_ALIASES.get(key, default)


def normalize_agent_status(val: object, default: AgentStatus = AgentStatus.IDLE) -> AgentStatus:
    if isinstance(val, AgentStatus):
        return val
    key = str(val or "").strip().lower()
    return _AGENT_STATUS_ALIASES.get(key, default)


def normalize_comp_overall(val: object, default: CompOverall = CompOverall.FAIL) -> CompOverall:
    if isinstance(val, CompOverall):
        return val
    key = str(val or "").strip().lower()
    return _COMP_OVERALL_ALIASES.get(key, default)


def runtime_limits(cfg: dict | None = None) -> dict[str, int]:
    """Single canonical runtime limits parser used by UI, MCP, plan_engine, failover, and SessionStore."""
    c = cfg if isinstance(cfg, dict) else {}
    raw_r = c.get("retry") if isinstance(c.get("retry"), dict) else {}
    bd = raw_r.get("brain_driven") if isinstance(raw_r.get("brain_driven"), dict) else {}
    legacy_raw = c.get("max_retries", 2)
    legacy_max = int(2 if legacy_raw is None else legacy_raw)
    if "max" in bd and bd.get("max") is not None:
        brain_max = int(bd.get("max"))
    else:
        brain_max = legacy_max
    return {
        "max_total_run_sec": max(10, int(c.get("max_total_run_sec", 1800) or 1800)),
        "max_parallel_agents": max(1, int(c.get("max_parallel_agents", 3) or 3)),
        "max_retries": max(0, min(10, brain_max)),
        "max_retries_per_run": max(0, min(50, int(raw_r.get("max_retries_per_run", 8) if "max_retries_per_run" in raw_r else 8))),
        "max_attempts_per_agent": max(1, min(10, int(raw_r.get("max_attempts_per_agent", 3) or 3))),
        "max_context_tokens": max(1000, int(c.get("max_context_tokens", 12000) or 12000)),
        "max_diff_chars": max(500, int(c.get("max_diff_chars", 5000) or 5000)),
    }

BASE_ESSENTIAL_ENV = (
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "PATHEXT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
    "HOME",
    "APPDATA",
    "LOCALAPPDATA",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "LANG",
    "LC_ALL",
    "TERM",
    "COLORTERM",
)

DEFAULT_VERIFY_ALLOWLIST: tuple[tuple[str, ...], ...] = (
    ("python", "-m", "unittest"),
    ("python", "-m", "pytest"),
    ("python", "-m", "py_compile"),
    ("python", "-m", "compileall"),
    ("pytest",),
    ("npm", "test"),
    ("npm", "run", "build"),
    ("npm", "run", "lint"),
    ("npm", "run", "test"),
    ("pnpm", "test"),
    ("yarn", "test"),
    ("cargo", "test"),
    ("cargo", "check"),
    ("go", "test"),
    ("go", "vet"),
    ("dotnet", "test"),
    ("tsc",),
    ("ruff",),
    ("mypy",),
)


# ---------------- 1b. Verify Command Validation & Argv Runner ----------------

def split_verify_args(cmd: str) -> list[str]:
    """Split a single command line cleanly on Windows and POSIX without retaining outer quotes."""
    raw = (cmd or "").strip()
    if not raw:
        return []
    if os.name == "nt":
        tokens = shlex.split(raw, posix=False)
        cleaned: list[str] = []
        for tok in tokens:
            if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                cleaned.append(tok[1:-1])
            else:
                cleaned.append(tok)
        return cleaned
    return shlex.split(raw, posix=True)


def _norm_prog(tok: str) -> str:
    name = Path(tok.strip('"').strip("'")).name.lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if name.endswith(ext):
            name = name[: -len(ext)]
    if name in ("python3", "py") or re.fullmatch(r"python3?(?:\.\d+)*", name):
        return "python"
    return name


def _load_extra_allowlist(extra_prefixes: list[str] | None) -> list[tuple[str, ...]]:
    parsed: list[tuple[str, ...]] = []
    for raw in extra_prefixes or []:
        s = str(raw or "").strip()
        if not s or _SHELL_META_RE.search(s):
            continue
        toks = split_verify_args(s)
        if toks:
            parsed.append((_norm_prog(toks[0]), *(t.lower() for t in toks[1:])))
    return parsed


def check_verify_command(
    cmd: str,
    approved_cmds: list[str] | set[str] | None = None,
    extra_allowlist: list[str] | None = None,
) -> dict:
    """Validate verify_cmd against metacharacters and the default + config allow-list."""
    raw = (cmd or "").strip()
    if not raw:
        return {"ok": True, "needs_approval": False, "approved": True, "has_metachars": False, "reason": "", "args": []}

    approved_set = {str(x).strip() for x in (approved_cmds or []) if str(x).strip()}
    has_meta = bool(_SHELL_META_RE.search(raw))
    is_approved = raw in approved_set

    if has_meta and not is_approved:
        return {
            "ok": False,
            "needs_approval": True,
            "approved": False,
            "has_metachars": True,
            "reason": "Custom command: needs your approval (shell metacharacters rejected unless approved)",
            "args": [],
        }

    try:
        args = split_verify_args(raw)
    except ValueError as exc:
        return {
            "ok": False,
            "needs_approval": not is_approved,
            "approved": is_approved,
            "has_metachars": has_meta,
            "reason": f"Invalid verify command syntax: {exc}",
            "args": [],
        }

    if not args:
        return {"ok": True, "needs_approval": False, "approved": True, "has_metachars": False, "reason": "", "args": []}

    norm = [_norm_prog(args[0])] + [a.lower() for a in args[1:]]
    prefixes = list(DEFAULT_VERIFY_ALLOWLIST) + _load_extra_allowlist(extra_allowlist)
    allowlisted = (not has_meta) and any(tuple(norm[: len(p)]) == p for p in prefixes)

    if allowlisted or is_approved:
        return {
            "ok": True,
            "needs_approval": False,
            "approved": True,
            "allowlisted": allowlisted,
            "has_metachars": has_meta,
            "reason": "",
            "args": args,
        }

    return {
        "ok": False,
        "needs_approval": True,
        "approved": False,
        "allowlisted": False,
        "has_metachars": has_meta,
        "reason": f"Custom command: needs your approval ({raw})",
        "args": args,
    }


def _resolve_verify_executable(prog: str, cwd: Path) -> str:
    low = prog.lower()
    if low in ("python", "python3"):
        for cand in (
            cwd / ".venv" / "Scripts" / "python.exe",
            cwd / ".venv" / "bin" / "python",
        ):
            if cand.is_file():
                return str(cand.resolve())
        return sys.executable
    p = Path(prog)
    if p.is_file():
        return str(p.resolve())
    found = shutil.which(prog)
    return found or prog


def split_verify_lines(raw_cmd: str) -> list[str]:
    """Split multi-line merged verify strings into single commands without shell chaining."""
    out: list[str] = []
    for line in (raw_cmd or "").splitlines():
        s = line.strip()
        if s and s not in out:
            out.append(s)
    return out


def run_safe_verify(
    cmd: str,
    cwd: str | Path,
    approved_cmds: list[str] | set[str] | None = None,
    extra_allowlist: list[str] | None = None,
    timeout: int = 60,
    env: dict[str, str] | None = None,
    log_root: str | Path | None = None,
    agent_id: str = "",
    run_id: str = "",
) -> tuple[int, str]:
    """Execute one or more newline-separated verify commands strictly as shell=False argv."""
    cmds = split_verify_lines(cmd)
    if not cmds:
        return 0, ""

    work_dir = Path(cwd).resolve()
    track_root = Path(log_root).resolve() if log_root else work_dir
    out_logs: list[str] = []

    for single in cmds:
        verdict = check_verify_command(single, approved_cmds=approved_cmds, extra_allowlist=extra_allowlist)
        if not verdict["ok"]:
            return -1, verdict["reason"]
        args = list(verdict["args"])
        args[0] = _resolve_verify_executable(args[0], work_dir)
        try:
            proc = subprocess.Popen(
                args,
                cwd=work_dir,
                env=env,
                shell=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            attach_to_job(proc)
            register_pid(track_root, proc, task_id=f"verify_{uuid.uuid4().hex[:6]}", agent_id=agent_id, run_id=run_id)
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                kill_proc_tree(proc)
                out_logs.append(f"$ {single}\nVerify timed out ({timeout}s)")
                return -1, redact.redact_secrets("\n".join(out_logs))
            finally:
                unregister_pid(track_root, proc.pid)

            combined = redact.redact_secrets(f"{stdout or ''}\n{stderr or ''}".strip())
            if proc.returncode != 0:
                return proc.returncode, combined or f"Verify exited {proc.returncode}"
            if combined:
                out_logs.append(f"$ {single} (exit=0)\n{combined}")
        except OSError as exc:
            return -1, redact.redact_secrets(f"Failed to launch verify command `{single}`: {exc}")

    return 0, "\n".join(out_logs)


# ---------------- 1f. Restricted OpenCode Child Environment ----------------

def restricted_opencode_env(cfg: dict | None = None) -> dict[str, str]:
    """Build a minimal environment for OpenCode CLI children without leaking host secrets."""
    cfg = cfg or {}
    env: dict[str, str] = {}
    for key in BASE_ESSENTIAL_ENV:
        if key in os.environ:
            env[key] = os.environ[key]
    for key, val in os.environ.items():
        if key.startswith("OPENCODE_"):
            env[key] = val
    for key in cfg.get("env_passthrough") or []:
        name = str(key).strip()
        if name and name in os.environ:
            env[name] = os.environ[name]
    return env


def restricted_verify_env(cfg: dict | None = None) -> dict[str, str]:
    """Minimal environment for allow-listed verify subprocesses (adds venv/Python path vars, omits secrets)."""
    env = restricted_opencode_env(cfg)
    for key in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONNOUSERSITE"):
        if key in os.environ:
            env[key] = os.environ[key]
    return env


# ---------------- 1d. Win32 Job Object + Persistent .orch/pids.json ----------------

def _ensure_job_object():
    global _JOB_HANDLE
    if os.name != "nt":
        return None
    with _JOB_LOCK:
        if _JOB_HANDLE is not None:
            return _JOB_HANDLE
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)

            class _IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", _IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            k32.CreateJobObjectW.restype = wintypes.HANDLE
            k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
            k32.SetInformationJobObject.restype = wintypes.BOOL
            job = k32.CreateJobObjectW(None, None)
            if not job:
                return None
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not k32.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info)):
                k32.CloseHandle(job)
                return None
            _JOB_HANDLE = job
        except Exception:
            _JOB_HANDLE = None
        return _JOB_HANDLE


def attach_to_job(proc: subprocess.Popen) -> bool:
    """Attach a spawned child process on Windows to the server's KillOnJobClose Job Object."""
    if os.name != "nt":
        return False
    job = _ensure_job_object()
    if not job:
        return False
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        return bool(k32.AssignProcessToJobObject(job, wintypes.HANDLE(int(proc._handle))))
    except Exception:
        return False


def _win_process_create_time(pid: int) -> int | None:
    if os.name != "nt":
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetProcessTimes.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        # PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return None
        try:
            exit_code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(h, ctypes.byref(exit_code)) or exit_code.value != 259:  # STILL_ACTIVE
                return None
            c_t = wintypes.FILETIME()
            e_t = wintypes.FILETIME()
            k_t = wintypes.FILETIME()
            u_t = wintypes.FILETIME()
            if not k32.GetProcessTimes(h, ctypes.byref(c_t), ctypes.byref(e_t), ctypes.byref(k_t), ctypes.byref(u_t)):
                return None
            return (int(c_t.dwHighDateTime) << 32) | int(c_t.dwLowDateTime)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        return _win_process_create_time(pid) is not None
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _win_exe_path(pid: int) -> str:
    if os.name != "nt":
        return ""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        h = k32.OpenProcess(0x1000, False, int(pid))
        if h:
            try:
                buf = ctypes.create_unicode_buffer(1024)
                sz = wintypes.DWORD(1024)
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                    return buf.value
            finally:
                k32.CloseHandle(h)
    except Exception:
        pass
    return ""


def _process_cmdline(pid: int) -> str:
    if os.name == "nt":
        try:
            ps = subprocess.run(
                ["powershell", "-NoProfile", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
                capture_output=True,
                text=True,
                timeout=3,
                shell=False,
            )
            if ps.returncode == 0 and ps.stdout.strip():
                return ps.stdout.strip()
        except Exception:
            pass
        return _win_exe_path(pid)
    stat_p = Path(f"/proc/{pid}/cmdline")
    if stat_p.is_file():
        return stat_p.read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
    return ""


def _cmd_hash(cmd: list[str] | str) -> str:
    txt = " ".join(str(x) for x in cmd) if isinstance(cmd, (list, tuple)) else str(cmd or "")
    return hashlib.sha256(txt.encode("utf-8", errors="replace")).hexdigest()[:24]


def pid_identity(pid: int, cmd_hint: list[str] | str = "") -> tuple[int, str]:
    ctime = _win_process_create_time(pid) if os.name == "nt" else None
    if ctime is None:
        ctime = int(time.time() * 1000)
    cmd = (cmd_hint if isinstance(cmd_hint, str) else " ".join(str(x) for x in cmd_hint)).strip()
    if not cmd:
        cmd = _win_exe_path(pid) if os.name == "nt" else _process_cmdline(pid)
    return ctime, _cmd_hash(cmd)


def _pids_file(root: Path) -> Path:
    return root.resolve() / ".orch" / "pids.json"


def register_pid(
    root: Path,
    proc: subprocess.Popen,
    task_id: str = "",
    agent_id: str = "",
    run_id: str = "",
) -> None:
    """Persist child pid + creation time + command-line hash to .orch/pids.json."""
    fp = _pids_file(root)
    ctime, chash = pid_identity(proc.pid, proc.args if hasattr(proc, "args") else "")
    exe_name = Path(str(proc.args[0])).name.lower() if isinstance(getattr(proc, "args", None), (list, tuple)) and proc.args else ""
    entry = {
        "pid": int(proc.pid),
        "create_time": ctime,
        "cmd_hash": chash,
        "exe": exe_name,
        "task_id": task_id,
        "agent_id": agent_id,
        "run_id": run_id,
        "ts": time.time(),
    }
    with _PID_LOCK:
        fp.parent.mkdir(parents=True, exist_ok=True)
        cur: list[dict] = []
        if fp.is_file():
            try:
                cur = json.loads(fp.read_text(encoding="utf-8")) or []
            except Exception:
                cur = []
        cur = [x for x in cur if x.get("pid") != entry["pid"]]
        cur.append(entry)
        tmp = fp.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(cur, indent=2), encoding="utf-8")
        try:
            _atomic_replace(tmp, fp)
        except OSError:
            pass


def unregister_pid(root: Path, pid: int) -> None:
    fp = _pids_file(root)
    with _PID_LOCK:
        if not fp.is_file():
            return
        try:
            cur = json.loads(fp.read_text(encoding="utf-8")) or []
        except Exception:
            return
        nxt = [x for x in cur if int(x.get("pid") or -1) != int(pid)]
        if nxt:
            tmp = fp.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(json.dumps(nxt, indent=2), encoding="utf-8")
            try:
                _atomic_replace(tmp, fp)
            except OSError:
                pass
        else:
            try:
                fp.unlink()
            except OSError:
                pass


def kill_pid_tree(pid: int) -> None:
    if pid <= 0:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(pid))], capture_output=True)
    else:
        try:
            os.kill(int(pid), 9)
        except OSError:
            pass


def kill_proc_tree(proc: subprocess.Popen) -> None:
    kill_pid_tree(proc.pid)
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


def kill_stale_pids(root: str | Path) -> list[int]:
    """Kill leftover worker PIDs from .orch/pids.json only if creation time & command still match."""
    fp = _pids_file(Path(root))
    killed: list[int] = []
    with _PID_LOCK:
        if not fp.is_file():
            return []
        try:
            entries = json.loads(fp.read_text(encoding="utf-8")) or []
        except Exception:
            entries = []
        for entry in entries:
            pid = int(entry.get("pid") or 0)
            if pid <= 0 or pid == os.getpid():
                continue
            live_ctime = _win_process_create_time(pid) if os.name == "nt" else None
            if os.name == "nt":
                if live_ctime is None or int(live_ctime) != int(entry.get("create_time") or -1):
                    continue
            elif not _process_alive(pid):
                continue
            live_cmd = _process_cmdline(pid)
            exe_ok = bool(entry.get("exe") and live_cmd and entry["exe"].removesuffix(".exe") in live_cmd.lower())
            hash_ok = bool(live_cmd and entry.get("cmd_hash") and _cmd_hash(live_cmd) == entry.get("cmd_hash"))
            if not hash_ok and not exe_ok:
                continue
            if entry.get("exe") and live_cmd and entry["exe"].removesuffix(".exe") not in live_cmd.lower():
                continue
            kill_pid_tree(pid)
            killed.append(pid)
        try:
            fp.unlink()
        except OSError:
            pass
    return killed


# ---------------- 1e. Single-Instance Lock (.agent-orch/server.lock) ----------------

def lock_file_path(cwd: str | Path) -> Path:
    return Path(cwd).resolve() / ".agent-orch" / "server.lock"


def _read_live_lock(fp: Path) -> dict | None:
    if not fp.is_file():
        return None
    try:
        data = json.loads(fp.read_text(encoding="utf-8"))
        pid = int(data.get("pid") or 0)
        if not _process_alive(pid):
            return None
        if os.name == "nt" and data.get("create_time"):
            live_ct = _win_process_create_time(pid)
            if live_ct is None or int(live_ct) != int(data["create_time"]):
                return None
        return data
    except Exception:
        return None


def is_locked_by_other(cwd: str | Path) -> dict | None:
    """Return active lock dict if another live PID holds server.lock for cwd, else None."""
    info = _read_live_lock(lock_file_path(cwd))
    if info and int(info.get("pid") or 0) != os.getpid():
        return info
    return None


_USER_SID_CACHE: str | None = None


def _get_user_sid() -> str | None:
    global _USER_SID_CACHE
    if _USER_SID_CACHE is not None:
        return _USER_SID_CACHE or None
    if os.name != "nt":
        _USER_SID_CACHE = ""
        return None
    who = shutil.which("whoami") or r"C:\Windows\System32\whoami.exe"
    try:
        p = subprocess.run([who, "/user", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=5, creationflags=0x08000000)
        if p.returncode == 0 and "," in p.stdout:
            sid = p.stdout.strip().splitlines()[-1].strip().strip('"').split('","')[-1].strip('"')
            if sid.startswith("S-"):
                _USER_SID_CACHE = sid
                return sid
    except Exception:
        pass
    _USER_SID_CACHE = ""
    return None


def _restrict_file_user_only(fp: Path) -> None:
    """Restrict server.lock permissions to current user (0o600 POSIX, user-only DACL on Windows)."""
    if os.name != "nt":
        try:
            os.chmod(fp, 0o600)
        except OSError:
            pass
        return
    sid = _get_user_sid()
    if not sid:
        return
    ic = shutil.which("icacls") or r"C:\Windows\System32\icacls.exe"
    try:
        subprocess.run([ic, str(fp), "/inheritance:r", "/grant:r", f"*{sid}:F"], capture_output=True, text=True, timeout=5, creationflags=0x08000000)
    except Exception:
        pass


def acquire_server_lock(cwd: str | Path, port: int = 0, token: str = "") -> dict:
    """Acquire .agent-orch/server.lock for cwd; raise RuntimeError if another live server owns it."""
    root = Path(cwd).resolve()
    fp = lock_file_path(root)
    with _LOCK_HANDLE_LOCK:
        other = is_locked_by_other(root)
        if other:
            raise RuntimeError(
                f"Another agent-orch server is already running on {root} "
                f"(pid={other.get('pid')}, port={other.get('port')}, started={other.get('started')})"
            )
        cur_same = _read_live_lock(fp)
        eff_port = int(port or 0) or (int(cur_same.get("port") or 0) if cur_same and int(cur_same.get("pid") or 0) == os.getpid() else 0)
        eff_token = (token or "").strip() or (
            str(cur_same.get("token") or "") if cur_same and int(cur_same.get("pid") or 0) == os.getpid() else ""
        )
        fp.parent.mkdir(parents=True, exist_ok=True)
        ct = _win_process_create_time(os.getpid()) if os.name == "nt" else None
        payload = {
            "pid": os.getpid(),
            "port": eff_port,
            "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "create_time": ct,
        }
        if eff_token:
            payload["token"] = eff_token
        tmp = fp.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        _atomic_replace(tmp, fp)
        _restrict_file_user_only(fp)
        _HELD_LOCKS[root] = payload
        return payload


def release_server_lock(cwd: str | Path) -> None:
    """Release .agent-orch/server.lock if owned by the current process."""
    root = Path(cwd).resolve()
    fp = lock_file_path(root)
    with _LOCK_HANDLE_LOCK:
        _HELD_LOCKS.pop(root, None)
        if fp.is_file():
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                if int(data.get("pid") or 0) == os.getpid():
                    fp.unlink()
            except Exception:
                pass


def release_all_held_locks() -> None:
    with _LOCK_HANDLE_LOCK:
        roots = list(_HELD_LOCKS.keys())
    for r in roots:
        release_server_lock(r)


def has_server_lock(cwd: str | Path) -> bool:
    """True when our current process holds server.lock for cwd."""
    root = Path(cwd).resolve()
    fp = lock_file_path(root)
    info = _read_live_lock(fp)
    return bool(info and int(info.get("pid") or 0) == os.getpid())


# ---------------- P0-1: Verified OpenCode Permissions & Metadata Tripwire ----------------

DEFAULT_TRIPWIRE_PATHS: tuple[str, ...] = ("~/.ssh", "~/.gitconfig", "~/.npmrc", "~/.aws", "~/.config/gh", "../.env")
OPENCODE_INJECT_MARKER = fs_utils.OPENCODE_INJECT_MARKER
_OPENCODE_CFG_LOCK = threading.Lock()
_OPENCODE_CFG_ACTIVE: dict[Path, dict] = {}


def is_opencode_injected_path(path: str | Path) -> bool:
    """True if path points to a temporary agent-orch injected .opencode/opencode.jsonc file."""
    p = Path(path)
    if p.name != "opencode.jsonc" or p.parent.name != ".opencode":
        return False
    try:
        rp = p.resolve()
        if rp in _OPENCODE_CFG_ACTIVE:
            return True
        if rp.is_file():
            return fs_utils.is_opencode_injected_content(rp.read_bytes())
    except OSError:
        return False
    return False


def _safe_home_dir() -> Path | None:
    try:
        return Path.home().resolve()
    except (OSError, RuntimeError):
        return None


def _drive_case_variants(ws_posix: str) -> list[str]:
    if len(ws_posix) >= 2 and ws_posix[1] == ":" and ws_posix[0].isalpha():
        return list(dict.fromkeys([ws_posix[0].upper() + ws_posix[1:], ws_posix[0].lower() + ws_posix[1:]]))
    return [ws_posix]


def restricted_opencode_permissions(cwd: str | Path) -> dict:
    """Build verified OpenCode v2.5.0 permissions scoping built-in tools to cwd and blocking web/MCP/.env."""
    ws_posix = Path(cwd).resolve().as_posix().rstrip("/")
    variants = _drive_case_variants(ws_posix)
    ext_denies = ("/*", "/**", "?:/*", "?:/**", "?:\\*", "?:\\**", "../*", "../**")

    def _scoped(action: str) -> list[dict]:
        rules = [{"action": action, "resource": p, "effect": "allow"} for p in ("*", "**")]
        rules.extend({"action": action, "resource": p, "effect": "deny"} for p in ext_denies)
        for base in variants:
            rules.extend([{"action": action, "resource": f"{base}/*", "effect": "allow"}, {"action": action, "resource": f"{base}/**", "effect": "allow"}])
        return rules

    secret_denies = [{"action": "read", "resource": p, "effect": "deny"} for p in ("*.env", "*.env.*", "**/.env", "**/.env.*", "*.pem", "**/*.pem", "*id_rsa*", "**/*id_rsa*")]
    secret_denies.extend({"action": "read", "resource": p, "effect": "allow"} for p in ("*.env.example", "**/.env.example"))
    extra = [{"action": a, "resource": "*", "effect": "deny"} for a in ("webfetch", "websearch", "mcp", "browser")]
    return {"$schema": "https://opencode.ai/config.json", "permissions": _scoped("read") + secret_denies + _scoped("edit") + _scoped("glob") + _scoped("grep") + extra}


@contextmanager
def opencode_worker_permissions(cwd: str | Path, cfg: dict | None = None, state_root: str | Path | None = None):
    """Temporarily merge & apply verified .opencode/opencode.jsonc permissions in cwd with crash ledger restore."""
    if not bool((cfg or {}).get("opencode_permission_restrict", True)):
        yield False
        return
    root = Path(cwd).resolve()
    oc_dir, cfg_file = root / ".opencode", root / ".opencode" / "opencode.jsonc"
    ledger_fp = fs_utils.inject_ledger_path(Path(state_root).resolve() if state_root else root)
    with _OPENCODE_CFG_LOCK:
        entry = _OPENCODE_CFG_ACTIVE.get(cfg_file)
        if entry is None:
            existed_file = cfg_file.is_file()
            orig_bytes = cfg_file.read_bytes() if existed_file else None
            entry = {"count": 0, "existed_dir": oc_dir.exists(), "existed_file": existed_file, "orig_bytes": orig_bytes, "ledger_fp": ledger_fp}
            _OPENCODE_CFG_ACTIVE[cfg_file] = entry
        entry["count"] += 1
        if entry["count"] == 1:
            policy = fs_utils.build_injected_opencode_jsonc(entry["orig_bytes"], restricted_opencode_permissions(root))
            rec = {
                "cfg_path": str(cfg_file), "oc_dir": str(oc_dir), "pid": os.getpid(),
                "create_time": (_win_process_create_time(os.getpid()) or 0) if os.name == "nt" else 0,
                "existed_dir": entry["existed_dir"], "existed_file": entry["existed_file"],
                "orig_b64": base64.b64encode(entry["orig_bytes"]).decode("ascii") if entry["orig_bytes"] is not None else None,
            }
            fs_utils.update_inject_ledger(ledger_fp, lambda d: d.__setitem__(str(cfg_file), rec))
            oc_dir.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text(policy, encoding="utf-8")
    try:
        yield True
    finally:
        with _OPENCODE_CFG_LOCK:
            entry = _OPENCODE_CFG_ACTIVE.get(cfg_file)
            if entry is not None:
                entry["count"] -= 1
                if entry["count"] <= 0:
                    _OPENCODE_CFG_ACTIVE.pop(cfg_file, None)
                    try:
                        if entry["existed_file"] and entry["orig_bytes"] is not None:
                            cfg_file.write_bytes(entry["orig_bytes"])
                        elif cfg_file.exists():
                            cfg_file.unlink()
                        if not entry["existed_dir"] and oc_dir.is_dir() and not any(oc_dir.iterdir()):
                            oc_dir.rmdir()
                    except OSError:
                        pass
                    fs_utils.update_inject_ledger(entry["ledger_fp"], lambda d: d.pop(str(cfg_file), None))


def recover_injected_opencode_configs(cwd: str | Path) -> int:
    """Restore or remove stale injected .opencode/opencode.jsonc files left by a crashed process."""
    ledger_fp = fs_utils.inject_ledger_path(cwd)
    if not ledger_fp.is_file():
        return 0
    recovered = [0]

    def _clean(data: dict) -> dict:
        for key, rec in list(data.items()):
            pid = int((rec or {}).get("pid") or 0)
            cfg_fp = Path(str((rec or {}).get("cfg_path") or key))
            if pid == os.getpid() and cfg_fp in _OPENCODE_CFG_ACTIVE:
                continue
            ctime = int((rec or {}).get("create_time") or 0)
            alive = pid > 0 and _process_alive(pid)
            if alive and os.name == "nt" and ctime > 0:
                cur_c = _win_process_create_time(pid)
                alive = cur_c is None or cur_c == ctime
            if alive:
                continue
            oc_dir = Path(str((rec or {}).get("oc_dir") or cfg_fp.parent))
            try:
                if rec.get("existed_file") and rec.get("orig_b64") is not None:
                    cfg_fp.parent.mkdir(parents=True, exist_ok=True)
                    cfg_fp.write_bytes(base64.b64decode(rec["orig_b64"]))
                    recovered[0] += 1
                elif cfg_fp.is_file() and fs_utils.is_opencode_injected_content(cfg_fp.read_bytes()):
                    cfg_fp.unlink()
                    recovered[0] += 1
                if not rec.get("existed_dir") and oc_dir.is_dir() and not any(oc_dir.iterdir()):
                    oc_dir.rmdir()
            except OSError:
                continue
            data.pop(key, None)
        return data

    fs_utils.update_inject_ledger(ledger_fp, _clean)
    return recovered[0]


def resolve_tripwire_targets(workspace_root: str | Path, cfg: dict | None = None) -> list[tuple[str, Path]]:
    """Resolve configurable outside-workspace tripwire paths without reading any file contents."""
    c = cfg or {}
    raw_list = c.get("tripwire_paths")
    items = list(DEFAULT_TRIPWIRE_PATHS) if raw_list is None else [str(x).strip() for x in (raw_list or []) if str(x).strip()]
    ws_root, home = Path(workspace_root).resolve(), _safe_home_dir()
    resolved: list[tuple[str, Path]] = []
    seen_labels: set[str] = set()
    for raw in items:
        label = raw.replace("\\", "/")
        upper = label.upper()
        if label.startswith("~/") or label == "~":
            target = ((home / label[2:]).resolve() if len(label) > 2 else home) if home else None
        elif upper.startswith("%USERPROFILE%/") or upper == "%USERPROFILE%":
            target = ((home / label[14:]).resolve() if len(label) > 13 else home) if home else None
        else:
            p = Path(label)
            target = p.resolve() if p.is_absolute() else (ws_root / p).resolve()
        if target is None or label in seen_labels:
            continue
        seen_labels.add(label)
        resolved.append((label, target))
    return resolved


def _stat_tripwire_target(target: Path) -> dict:
    """Capture strict metadata-only snapshot (existence, kind, mtime_ns, size) via lstat/scandir ONLY."""
    try:
        st = target.lstat()
    except OSError:
        return {"exists": False, "kind": "missing", "mtime_ns": 0, "size": 0, "entries": {}}
    is_dir = bool(os.path.isdir(target)) if not target.is_symlink() else False
    snap = {"exists": True, "kind": "dir" if is_dir else ("symlink" if target.is_symlink() else "file"), "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))), "size": 0 if is_dir else int(st.st_size), "entries": {}}
    if not is_dir:
        return snap
    entries: dict[str, tuple[str, int, int]] = {}
    queue: list[tuple[Path, int]] = [(target, 0)]
    while queue and len(entries) < 400:
        cur_dir, depth = queue.pop(0)
        try:
            with os.scandir(cur_dir) as it:
                children = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        for ch in children:
            if len(entries) >= 400:
                break
            try:
                cst = ch.stat(follow_symlinks=False)
                ch_dir = ch.is_dir(follow_symlinks=False)
                entries[Path(ch.path).relative_to(target).as_posix()] = ("dir" if ch_dir else "file", int(getattr(cst, "st_mtime_ns", int(cst.st_mtime * 1e9))), 0 if ch_dir else int(cst.st_size))
                if ch_dir and depth < 3:
                    queue.append((Path(ch.path), depth + 1))
            except OSError:
                continue
    snap["entries"] = entries
    return snap


def capture_tripwire_snapshot(workspace_root: str | Path, cfg: dict | None = None) -> dict[str, dict]:
    """Snapshot outside-workspace sensitive path metadata (NEVER opens or hashes contents)."""
    return {label: _stat_tripwire_target(target) for label, target in resolve_tripwire_targets(workspace_root, cfg)}


def diff_tripwire_snapshots(before: dict | None, after: dict | None) -> list[dict]:
    """Compare metadata-only tripwire snapshots and report any created/modified/deleted path."""
    b_map, a_map = before or {}, after or {}
    empty = {"exists": False, "kind": "missing", "mtime_ns": 0, "size": 0, "entries": {}}
    events: list[dict] = []
    for label in sorted(set(b_map) | set(a_map)):
        b, a, sl = b_map.get(label) or empty, a_map.get(label) or empty, redact.redact_secrets(label)
        if not b.get("exists") and a.get("exists"):
            events.append({"path": sl, "event": "created", "detail": str(a.get("kind") or "file")})
        elif b.get("exists") and not a.get("exists"):
            events.append({"path": sl, "event": "deleted", "detail": str(b.get("kind") or "file")})
        elif not b.get("exists") and not a.get("exists"):
            continue
        elif b.get("kind") != a.get("kind"):
            events.append({"path": sl, "event": "modified", "detail": f"{b.get('kind')}->{a.get('kind')}"})
        elif a.get("kind") == "dir":
            be, ae = b.get("entries") or {}, a.get("entries") or {}
            changed = [k for k in sorted(set(be) | set(ae)) if be.get(k) != ae.get(k)]
            if changed:
                events.append({"path": sl, "event": "modified", "detail": ", ".join(redact.redact_secrets(c) for c in changed[:4])})
            elif b.get("mtime_ns") != a.get("mtime_ns"):
                events.append({"path": sl, "event": "modified", "detail": "directory mtime"})
        elif b.get("mtime_ns") != a.get("mtime_ns") or b.get("size") != a.get("size"):
            events.append({"path": sl, "event": "modified", "detail": "metadata changed"})
    return events


def apply_tamper_and_tripwire_comp(comp: dict, base_hashes: dict | None, cur_hashes: dict | None, tripwire_before: dict | None, tripwire_after: dict | None) -> tuple[list[str], list[dict]]:
    """Apply real-workspace tamper detection and external tripwire findings onto comp in place."""
    tampered_files = [redact.redact_secrets(r) for r in sorted(set(base_hashes or {}) | set(cur_hashes or {})) if (base_hashes or {}).get(r) != (cur_hashes or {}).get(r)] if (base_hashes and cur_hashes is not None) else []
    if tampered_files:
        tl = tampered_files[:50]
        comp.update({"tamper_detected": True, "tampered_files": tl, "tamper_warning": "Needs attention: worker modified the real workspace", "overall": CompOverall.NEEDS_ATTENTION})
        comp["summary"] = redact.redact_secrets(f"Needs attention: worker modified the real workspace ({len(tl)} file(s): {', '.join(tl[:5])}{'...' if len(tl) > 5 else ''})")
    trip_events = diff_tripwire_snapshots(tripwire_before, tripwire_after)
    if trip_events:
        tp = [e["path"] for e in trip_events[:20]]
        warn = redact.redact_secrets(f"Needs attention: worker touched {', '.join(tp[:5])}")
        comp.update({"tripwire_detected": True, "tripwire_touched": tp, "tripwire_events": trip_events[:20], "tripwire_warning": warn, "overall": CompOverall.NEEDS_ATTENTION})
        comp["summary"] = warn if not tampered_files else redact.redact_secrets(f"{comp['summary']}; {warn}")
    return tampered_files, trip_events


def attach_tamper_and_tripwire_report(comp_report: dict, comp: dict) -> None:
    """Propagate tamper and tripwire warnings/risks into comp_report cleanly."""
    risks = list(comp_report.get("risks") or [])
    if comp.get("tamper_detected"):
        tl = list(comp.get("tampered_files") or [])
        comp_report.update({"tamper_detected": True, "tamper_warning": comp.get("tamper_warning") or "Needs attention: worker modified the real workspace", "tampered_files": tl})
        risks.insert(0, redact.redact_secrets(f"Needs attention: worker modified the real workspace: {', '.join(tl[:10])}"))
    if comp.get("tripwire_detected"):
        tp = list(comp.get("tripwire_touched") or [])
        comp_report.update({"tripwire_detected": True, "tripwire_warning": str(comp.get("tripwire_warning") or "Needs attention: worker touched sensitive path"), "tripwire_touched": tp})
        risks.insert(0, redact.redact_secrets(f"Needs attention: worker touched {', '.join(tp[:10])}"))
    if comp.get("tamper_detected") or comp.get("tripwire_detected"):
        comp_report["risks"] = risks[:12]

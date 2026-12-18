"""Server-side session state, SSE event publisher, and Brain->Agents->comp->Brain orchestrator."""

import asyncio
import atexit
import copy
import hashlib
import inspect
import json
import logging
from pathlib import Path
import tempfile
import threading
import time
from typing import Any
import uuid

import brain_adapter
import comp_engine
import failover
import fs_utils
import model_config
import optimizer
import plan_engine
import redact
import runner
import safety
import sandbox

MAX_UI_LOG_LINES = 2000
APP_ROOT = Path(__file__).resolve().parent
_ATEXIT_REGISTERED = False
_LOG = logging.getLogger("agent_orch.session_store")


def snapshot(obj: Any) -> Any:
    """Create a recursive deep copy safely preserving non-JSON types (bytes, StrEnum, tuples)."""
    return copy.deepcopy(obj)


def _call_compat(fn, *args, required: dict | None = None, optional: dict | None = None):
    """Invoke fn passing optional kwargs only when supported (including MagicMock side_effect wrappers)."""
    req = dict(required or {})
    opt = dict(optional or {})
    target_fn = getattr(fn, "side_effect", None) if hasattr(fn, "side_effect") and callable(getattr(fn, "side_effect", None)) else fn
    try:
        sig = inspect.signature(target_fn)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        if not has_varkw:
            opt = {k: v for k, v in opt.items() if k in sig.parameters}
    except (TypeError, ValueError):
        pass
    try:
        return fn(*args, **req, **opt)
    except TypeError as exc:
        msg = str(exc)
        if "unexpected keyword argument" in msg and opt:
            return fn(*args, **req)
        raise


def _enqueue_sse(q: asyncio.Queue, item: dict) -> None:
    """Enqueue an SSE item non-blocking; on overflow drain stale items and queue resync."""
    try:
        q.put_nowait(item)
    except asyncio.QueueFull:
        while not q.empty():
            try:
                q.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            q.put_nowait({"event": "resync", "data": "{}"})
        except asyncio.QueueFull:
            pass


class ApplyBlockedError(ValueError):
    """Structured error raised when apply_output requires verification override or per-file overwrite."""

    def __init__(self, code: str, message: str, detail: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


def _now_iso() -> str:
    return time.strftime("%H:%M:%S")


def _default_agent(slot: int, agent_id: str | None = None) -> dict:
    roles = {1: "Core", 2: "Implementer", 3: "Verifier"}
    aid = agent_id or f"agent-{slot}"
    return {
        "id": aid,
        "slot": slot,
        "index": slot,
        "name": f"Agent {slot}",
        "role": roles.get(slot, "Worker"),
        "tier": "",
        "model": "Auto",
        "model_used": "",
        "timeout_override": None,
        "timeout_limit": 0,
        "last_activity_ts": None,
        "failure_kind": "",
        "partial_work": {"count": 0, "files": [], "deleted": [], "diff_preview": "", "run_id": ""},
        "attempt": 0,
        "attempt_history": [],
        "retry_wait_until": None,
        "retry_next_model": "",
        "suggestions": [],
        "subtask": "",
        "target_files": [],
        "verify_cmd": "",
        "depends_on": [],
        "assigned": False,
        "status": "idle",
        "task_id": "",
        "started_at": None,
        "duration_sec": 0.0,
        "callback_errors": 0,
        "logs": [],
        "log_count": 0,
        "files_changed": [],
        "deleted_files": [],
        "out_of_scope_files": [],
        "diff": "",
        "lines_added": 0,
        "lines_deleted": 0,
        "verify_exit_code": None,
        "verify_error": "",
        "retry_feedback": "",
        "race_workdir": "",
        "branch": "",
        "commit": "",
    }


def _discover_projects(default_cwd: Path) -> list[dict]:
    items: list[dict] = []
    seen: set[str] = set()

    def _add(p: Path, check_parent_git: bool = False) -> None:
        rp = str(p.resolve())
        if rp in seen or not p.is_dir():
            return
        seen.add(rp)
        is_git = (p / ".git").exists()
        if check_parent_git and not is_git:
            is_git = fs_utils.validate_directory(rp).get("is_git_repo", False)
        items.append({"name": p.name or rp, "path": rp, "is_git_repo": is_git})

    _add(default_cwd, check_parent_git=True)
    for rec in fs_utils.load_recent_projects(APP_ROOT):
        _add(Path(rec["path"]))

    parent = default_cwd.parent
    tmp_root = Path(tempfile.gettempdir()).resolve()
    if parent.is_dir() and parent.resolve() != tmp_root:
        try:
            for p in sorted(parent.iterdir(), key=lambda x: x.name.lower()):
                if len(items) >= 16:
                    break
                if p.is_dir() and not p.name.startswith("."):
                    if any((p / mark).exists() for mark in (".git", "pyproject.toml", "package.json", "index.html", ".agent-orch", ".orch")):
                        _add(p)
        except OSError:
            pass
    return items


def _strip_transient_agent(a: dict) -> dict:
    """Copy an agent dict without heavy internal snapshot blobs."""
    return {k: v for k, v in a.items() if k != "snapshots"}


class SessionStore:
    """Thread-safe workspace state store driving Brain -> Agents -> comp -> Brain -> Output + SSE."""

    def __init__(self, default_cwd: str = ".") -> None:
        global _ATEXIT_REGISTERED
        self.cwd = Path(default_cwd).expanduser().resolve()
        self._lock = threading.RLock()
        self._state_cv = threading.Condition(self._lock)
        self._listeners: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._cancel_events: dict[str, threading.Event] = {}
        self._switch_events: dict[str, threading.Event] = {}
        self._pipeline_lock = threading.Lock()
        self._active_sandboxes: dict[str, sandbox.Sandbox] = {}
        self._agent_snapshots: dict[str, dict[str, str | None]] = {}
        self._undo_stack: list[dict] = []
        self._global_cancel = threading.Event()
        self._total_timeout_reason = ""
        self._standalone = brain_adapter.StandaloneBrainAdapter()
        self._antigravity = brain_adapter.AntigravityBrainAdapter(self._standalone)
        self._run_base_commit = ""
        self._run_repo_root: Path | None = None
        self._run_base_manifest: dict[str, bytes] = {}
        self._owns_lock = False
        self._closed = False
        self._threads: set[threading.Thread] = set()
        self._seen_cb_errors: set[str] = set()
        if not _ATEXIT_REGISTERED:
            atexit.register(safety.release_all_held_locks)
            _ATEXIT_REGISTERED = True
        if not safety.is_locked_by_other(self.cwd):
            safety.acquire_server_lock(self.cwd)
            self._owns_lock = True
            safety.kill_stale_pids(self.cwd)
            sandbox.cleanup_orphaned_worktrees(self.cwd, require_lock=True)
        self._state = self._load_or_init()

    def _start_thread(
        self,
        target,
        args: tuple = (),
        kwargs: dict | None = None,
        *,
        name: str | None = None,
    ) -> threading.Thread:
        holder: dict[str, threading.Thread] = {}

        def _runner() -> None:
            try:
                target(*args, **(kwargs or {}))
            finally:
                with self._lock:
                    t = holder.get("t")
                    if t is not None:
                        self._threads.discard(t)

        t = threading.Thread(target=_runner, name=name, daemon=True)
        holder["t"] = t
        with self._lock:
            if self._closed:
                return t
            self._threads.add(t)
        t.start()
        return t

    def close(self, timeout: float = 5.0) -> None:
        with self._state_cv:
            self._closed = True
            self._global_cancel.set()
            for ev in self._cancel_events.values():
                ev.set()
            self._state_cv.notify_all()
            pending = [t for t in self._threads if t is not threading.current_thread()]
        deadline = time.monotonic() + max(0.1, float(timeout))
        cur = threading.current_thread()
        while pending:
            for t in pending:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                if t.is_alive():
                    t.join(timeout=min(0.25, rem))
            if time.monotonic() >= deadline:
                break
            with self._lock:
                pending = [t for t in self._threads if t.is_alive() and t is not cur]
        if self._owns_lock:
            safety.release_server_lock(self.cwd)
            self._owns_lock = False

    def wait_for(self, predicate, timeout: float = 30.0) -> dict:
        """Event-driven state wait using internal Condition (no fixed polling sleep)."""
        deadline = time.monotonic() + timeout
        with self._state_cv:
            while True:
                snap = dict(self._state)
                snap["undo_available"] = bool(self._undo_stack)
                if predicate(snap):
                    return self.get_state()
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise AssertionError(
                        f"Timed out after {timeout}s waiting for condition; "
                        f"state={self._state.get('run_state')}/{self._state.get('brain', {}).get('stage')}"
                    )
                self._state_cv.wait(timeout=rem)

    def _state_file(self) -> Path:
        return self.cwd / ".agent-orch" / "session.json"

    def _fresh_state(self) -> dict:
        cfg = runner.load_config()
        tiers = cfg.get("tiers") or {}
        rcfg = failover.get_retry_config(cfg)
        lim = safety.runtime_limits(cfg)
        max_retries = lim["max_retries"]
        max_ctx_tokens = lim["max_context_tokens"]
        opt_cfg = model_config.optimizer_config()
        return {
            "run_id": uuid.uuid4().hex[:8],
            "project_name": self.cwd.name or str(self.cwd),
            "cwd": str(self.cwd),
            "is_git_repo": fs_utils.validate_directory(str(self.cwd)).get("is_git_repo", False),
            "state_seq": 0,
            "run_state": safety.RunState.IDLE,
            "run_started_at": None,
            "controller_tab_id": "",
            "comp_mode": "split",
            "auto_approve": False,
            "auto_retry": bool(rcfg["brain_driven"]["enabled"]),
            "optimizer_mode": opt_cfg["mode"],
            "optimizer_model": opt_cfg["model"],
            "timeout_defaults": failover.resolve_timeouts(cfg),
            "resume_partial": failover.resume_partial_policy(cfg),
            "approved_paid_providers": [],
            "max_retries": max_retries,
            "limits": dict(lim),
            "retry_counts": {},
            "run_retry_count": 0,
            "attempt_group": 1,
            "callback_errors": 0,
            "applied_runs": [],
            "approved_verify_cmds": [],
            "run_base_commit": "",
            "run_base_hashes": {},
            "brain": {
                "adapter_pref": "auto",
                "model": tiers.get("brain") or tiers.get("reasoning") or "google/gemini-3.6-flash",
                "stage": "Clarify",
                "review_status": "Idle",
                "review_error": "",
                "messages": [],
                "choice_chips": [],
                "context_files": [],
                "context_stats": {"count": 0, "total_size": 0, "total_tokens": 0, "budget_tokens": max_ctx_tokens, "over_budget": False},
                "plan": None,
                "original_prompt": "",
                "active_prompt": "",
                "optimizer": optimizer.empty_optimizer_state(mode=opt_cfg["mode"]),
                "link": {"available": False, "mode": "standalone", "fallback": False, "reason": "Checking..."},
            },
            "agents": [_default_agent(1), _default_agent(2), _default_agent(3)],
            "comp_result": None,
            "comp_report": None,
            "output": {
                "active_tab": "final",
                "final_text": "",
                "verdict": "",
                "diff": "",
                "verify_log": "",
                "staged_files": [],
                "staged_unverified": False,
                "apply_files": [],
                "applied": False,
            },
            "attention_pane": "",
            "banner_error": None,
        }

    def _load_or_init(self) -> dict:
        fp = self._state_file()
        if fp.is_file():
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("agents"), list):
                    fresh = self._fresh_state()
                    for k, v in fresh.items():
                        if k not in data:
                            data[k] = v
                    data["timeout_defaults"] = failover.resolve_timeouts(overrides=data.get("timeout_defaults") if isinstance(data.get("timeout_defaults"), dict) else None)
                    data["resume_partial"] = failover.resume_partial_policy(override=data.get("resume_partial"))
                    for k, v in fresh["brain"].items():
                        if k not in data["brain"]:
                            data["brain"][k] = v
                    for k, v in fresh["output"].items():
                        if k not in data["output"]:
                            data["output"][k] = v
                    # Ensure slot/name defaults for older sessions
                    for idx, ag in enumerate(data.get("agents") or []):
                        ag.setdefault("slot", ag.get("index") or (idx + 1))
                        ag.setdefault("name", f"Agent {ag['slot']}")
                        ag.setdefault("lines_added", 0)
                        ag.setdefault("lines_deleted", 0)
                        ag.setdefault("timeout_override", None)
                        ag.setdefault("timeout_limit", 0)
                        ag.setdefault("last_activity_ts", None)
                        ag.setdefault("failure_kind", "")
                        ag.setdefault("partial_work", {"count": 0, "files": [], "deleted": [], "diff_preview": "", "run_id": ""})
                        ag.setdefault("attempt", 0)
                        ag.setdefault("attempt_history", [])
                        ag.setdefault("retry_wait_until", None)
                        ag.setdefault("retry_next_model", "")
                        ag.setdefault("suggestions", [])
                        ag["status"] = safety.normalize_agent_status(ag.get("status"), default=safety.AgentStatus.IDLE)
                    data["run_state"] = safety.normalize_run_state(data.get("run_state"), default=safety.RunState.IDLE)
                    if isinstance(data.get("comp_result"), dict) and "overall" in data["comp_result"]:
                        data["comp_result"]["overall"] = safety.normalize_comp_overall(data["comp_result"].get("overall"))
                    data["limits"] = safety.runtime_limits(runner.load_config())
                    data["max_retries"] = int(data.get("max_retries") if data.get("max_retries") is not None else data["limits"]["max_retries"])
                    # Recover gracefully if server restarted mid-run
                    if data.get("run_state") in (safety.RunState.RUNNING, safety.RunState.PLANNING, safety.RunState.COMPARING, safety.RunState.CLARIFYING):
                        for a in data.get("agents") or []:
                            if a.get("status") in (safety.AgentStatus.RUNNING, safety.AgentStatus.PENDING, safety.AgentStatus.RETRYING):
                                a["status"] = safety.AgentStatus.STOPPED
                                a["retry_wait_until"] = None
                                a["verify_error"] = "Interrupted by server restart"
                        data["run_state"] = safety.RunState.IDLE
                        data["controller_tab_id"] = ""
                        opt = data["brain"].get("optimizer")
                        if isinstance(opt, dict) and opt.get("status") == "running":
                            opt["status"] = "skipped"
                            opt["reason"] = "Interrupted by restart"
                        if "running" in str(data["brain"].get("review_status") or "").lower() or "optimiz" in str(data["brain"].get("review_status") or "").lower() or "review" in str(data["brain"].get("review_status") or "").lower():
                            data["brain"]["review_status"] = "Interrupted by restart"
                    data["is_git_repo"] = fs_utils.validate_directory(str(self.cwd)).get("is_git_repo", False)
                    return data
            except (OSError, ValueError, TypeError):
                pass
        return self._fresh_state()

    def _persist(self) -> None:
        if self._closed or not self.cwd.is_dir():
            return
        self._state["state_seq"] = int(self._state.get("state_seq") or 0) + 1
        fp = self._state_file()
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp = fp.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        safe_state = redact.redact_obj(self._state)
        tmp.write_text(json.dumps(safe_state, indent=2), encoding="utf-8")
        for attempt in range(4):
            try:
                tmp.replace(fp)
                break
            except PermissionError:
                if attempt >= 3:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    break
                time.sleep(0.03 * (attempt + 1))
        self._state_cv.notify_all()

    def _emit(self, event: str, payload: dict) -> None:
        safe_payload = redact.redact_obj(payload)
        with self._lock:
            if isinstance(safe_payload, dict) and "state_seq" not in safe_payload:
                safe_payload = dict(safe_payload, state_seq=int(self._state.get("state_seq") or 0))
            raw = json.dumps(safe_payload)
            dead = []
            cb_inc = 0
            for loop, q in list(self._listeners):
                try:
                    loop.call_soon_threadsafe(_enqueue_sse, q, {"event": event, "data": raw})
                except Exception as exc:
                    dead.append((loop, q))
                    if "closed" not in str(exc).lower() and not getattr(loop, "is_closed", lambda: False)():
                        cb_inc += 1
                        safe_e = redact.redact_secrets(f"{type(exc).__name__}: {exc}")
                        sig = f"sse_emit:{safe_e}"
                        if sig not in self._seen_cb_errors:
                            self._seen_cb_errors.add(sig)
                            _LOG.warning("SSE listener callback failed: %s", safe_e)
            if cb_inc:
                self._state["callback_errors"] = int(self._state.get("callback_errors") or 0) + cb_inc
            for item in dead:
                self._listeners.discard(item)
            self._state_cv.notify_all()

    def _emit_run_state(self) -> None:
        with self._lock:
            payload = {
                "run_state": self._state["run_state"],
                "run_started_at": self._state.get("run_started_at"),
                "limits": dict(self._state.get("limits") or {}),
                "controller_tab_id": self._state.get("controller_tab_id") or "",
                "brain_stage": self._state["brain"]["stage"],
                "review_status": self._state["brain"].get("review_status", ""),
                "review_error": self._state["brain"].get("review_error", ""),
                "attention_pane": self._state["attention_pane"],
                "brain_link": dict(self._state["brain"]["link"]),
                "is_git_repo": self._state.get("is_git_repo", False),
                "callback_errors": int(self._state.get("callback_errors") or 0),
            }
        self._emit("run.state", payload)

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        with self._lock:
            self._listeners.add((loop, q))
        return q

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
        with self._lock:
            self._listeners.discard((loop, q))

    def _active_adapter(self, allow_cached: bool = True) -> tuple[brain_adapter.BrainAdapter, dict]:
        with self._lock:
            pref = self._state["brain"].get("adapter_pref") or "auto"
            link = self._antigravity.check_link(str(self.cwd), allow_cached=allow_cached)
            if pref == "standalone":
                info = {"available": False, "mode": "standalone", "fallback": False, "last_verified_ts": 0.0, "reason": "Standalone Brain selected"}
                self._state["brain"]["link"] = info
                return self._standalone, info
            self._state["brain"]["link"] = link
            if link.get("available"):
                return self._antigravity, link
            return self._standalone, link

    def get_demo_state(self, mode: str = "split", final: bool = False, optimizer_demo: str = "", reliability_demo: bool = False) -> dict:
        """Return deterministic rich demo state for ?demo=1|race|final|final_race|optimizer|optimizer_questions|reliability."""
        long_model = "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning-super-long-enterprise-preview-v2.5"
        long_path = "src/services/authentication/providers/very_long_nested_directory_name/oauth2_pkce_token_refresh_handler_implementation.py"
        long_logs = [f"[{i:02d}:12] [opencode] Step {i}: inspecting workspace and validating {long_path}" for i in range(1, 56)]
        long_subtask = (
            f"Implement PKCE refresh flow in {long_path}.\n"
            "Validate S256 code verifier hashes before minting refresh tokens.\n"
            "Rotate signing keys on clock skew recovery.\n"
            "Log sanitized audit events without exposing tokens."
        )
        all_passing = final or (mode == "race")
        rows = [
            {"id": "agent-1", "title": "OAuth PKCE handler", "role": "Core", "agent_id": "agent-1", "model": long_model, "subtask": long_subtask, "target_files": [long_path, "src/api/routes.py", "src/services/authentication/session_store.py"], "verify_cmd": "python -m py_compile app.py", "depends_on": []},
            {"id": "agent-2", "title": "Auth API routes", "role": "Implementer", "agent_id": "agent-2", "model": "google/gemini-3.6-flash", "subtask": "Wire /login and /refresh endpoints cleanly.", "target_files": ["src/api/routes.py"], "verify_cmd": "python -m compileall -q src", "depends_on": []},
            {"id": "agent-3", "title": "Integration auth tests", "role": "Verifier", "agent_id": "agent-3", "model": "nvidia/z-ai/glm-5.3-flash", "subtask": "Verify login & token refresh endpoints via unittest.", "target_files": ["tests/test_auth_flow.py"], "verify_cmd": "python -m unittest tests/test_auth_flow.py", "depends_on": ["agent-1", "agent-2"]},
        ]
        ag3_logs = (
            ["[00:01] Writing tests/test_auth_flow.py", "[00:12] Running python -m unittest tests/test_auth_flow.py", "[00:14] PASS: test_login_and_refresh OK (exit 0)"]
            if all_passing
            else ["[00:01] Writing tests/test_auth_flow.py", "[00:12] Running python -m unittest tests/test_auth_flow.py", "[00:14] FAIL: AssertionError: Expected 200 OK on /login, got 401"]
        )
        agents = [
            {
                "id": "agent-1", "slot": 1, "index": 1, "name": "Agent 1", "role": "Core", "model": long_model, "model_used": long_model,
                "subtask": long_subtask, "target_files": rows[0]["target_files"], "verify_cmd": rows[0]["verify_cmd"], "depends_on": [],
                "assigned": True, "status": "pass", "task_id": "demo1111", "started_at": time.time() - 18.4, "duration_sec": 18.4,
                "logs": long_logs, "log_count": len(long_logs), "files_changed": [long_path, "src/api/routes.py"], "out_of_scope_files": [],
                "lines_added": 28, "lines_deleted": 4,
                "diff": f"diff --git a/{long_path} b/{long_path}\n--- /dev/null\n+++ b/{long_path}\n@@ -0,0 +1,4 @@\n+def refresh_pkce(token: str) -> dict:\n+    return {{'token': token, 'ok': True}}",
                "verify_exit_code": 0, "verify_error": "", "retry_feedback": "", "race_workdir": "",
            },
            {
                "id": "agent-2", "slot": 2, "index": 2, "name": "Agent 2", "role": "Implementer", "model": "google/gemini-3.6-flash", "model_used": "google/gemini-3.6-flash",
                "subtask": rows[1]["subtask"], "target_files": ["src/api/routes.py"], "verify_cmd": rows[1]["verify_cmd"], "depends_on": [],
                "assigned": True, "status": "pass", "task_id": "demo2222", "started_at": time.time() - 12.0, "duration_sec": 9.4,
                "logs": ["[00:01] Reading src/api/routes.py", "[00:05] Added /login and /refresh handlers", "[00:09] Verify compileall passed (exit 0)"],
                "log_count": 3, "files_changed": ["src/api/routes.py"], "out_of_scope_files": [],
                "lines_added": 16, "lines_deleted": 2,
                "diff": "diff --git a/src/api/routes.py b/src/api/routes.py\n+def login():\n+    return {'status': 'ok'}",
                "verify_exit_code": 0, "verify_error": "", "retry_feedback": "", "race_workdir": "",
            },
            {
                "id": "agent-3", "slot": 3, "index": 3, "name": "Agent 3", "role": "Verifier", "model": "nvidia/z-ai/glm-5.3-flash", "model_used": "nvidia/z-ai/glm-5.3-flash",
                "subtask": rows[2]["subtask"], "target_files": ["tests/test_auth_flow.py"], "verify_cmd": rows[2]["verify_cmd"], "depends_on": ["agent-1", "agent-2"],
                "assigned": True, "status": "pass" if all_passing else "fail", "task_id": "demo3333", "started_at": time.time() - 25.0, "duration_sec": 14.2,
                "logs": ag3_logs, "log_count": len(ag3_logs), "files_changed": ["tests/test_auth_flow.py"], "out_of_scope_files": [],
                "lines_added": 12, "lines_deleted": 1,
                "diff": "diff --git a/tests/test_auth_flow.py b/tests/test_auth_flow.py\n+assert resp.status == 200",
                "verify_exit_code": 0 if all_passing else 1,
                "verify_error": "" if all_passing else "AssertionError: Expected 200 OK on /login, got 401",
                "retry_feedback": "" if all_passing else "Verify exited 1: Expected 200 OK on /login, got 401",
                "race_workdir": "",
            },
        ]

        goal_prompt = "Implement OAuth2 PKCE refresh flow, routes, and auth integration tests."
        msgs = [
            {"id": "m1", "sender": "user", "text": goal_prompt, "kind": "text", "ts": "12:10:01"},
            {"id": "m2", "sender": "brain", "text": "Split into 3 sections across Agent 1, Agent 2, and Agent 3.", "kind": "text", "engine": f"Brain (model {long_model})", "ts": "12:10:04"},
        ]
        demo_undo = None
        banner_err = None

        if mode == "race":
            comp = comp_engine.compare_race(str(self.cwd), agents, winner_id="agent-2")
            comp["prompt"] = goal_prompt
            if final:
                out_tab = "final"
                review_status = "Final ready"
                stage = "Final"
                run_state = "Done"
                final_txt = (
                    "# Final Output (Race Winner: Agent 2)\n\n"
                    "- Selected candidate: Agent 2 (`google/gemini-3.6-flash`, rank #1, rank metrics verified in 9.4s).\n"
                    "- Files ready to apply: `src/api/routes.py`.\n"
                    "- All integration checks passed with zero scope violations."
                )
            else:
                out_tab = "verdict"
                review_status = "Brain reviewing..."
                stage = "Review"
                run_state = "Reviewing"
                final_txt = ""
        else:
            if final:
                demo_conflicts = []
                comp = comp_engine._build_split_result(
                    agents,
                    demo_conflicts,
                    [
                        {"path": long_path, "content": "# ok", "deleted": False, "size": 4},
                        {"path": "src/api/routes.py", "content": "# merged", "deleted": False, "size": 8},
                        {"path": "tests/test_auth_flow.py", "content": "# pass", "deleted": False, "size": 6},
                    ],
                    "",
                    ["[Agent 1] status=pass", "[Agent 2] status=pass", "[Agent 3] status=pass", "[Integration Verify] Passed (exit 0)"],
                    True,
                    0,
                )
                out_tab = "final"
                review_status = "Final ready"
                stage = "Final"
                run_state = "Done"
                final_txt = (
                    "# Final Output (Split Integrated)\n\n"
                    "- Agent 1 (`PKCE`), Agent 2 (`routes.py`), and Agent 3 (`tests/test_auth_flow.py`) merged cleanly.\n"
                    "- Integrated verify passed (exit 0).\n"
                    "- Ready for workspace apply after confirmation."
                )
            else:
                demo_conflicts = [
                    {
                        "path": "src/api/routes.py",
                        "agent_a": "agent-1",
                        "agent_a_name": "Agent 1",
                        "agent_b": "agent-2",
                        "agent_b_name": "Agent 2",
                        "base": "def login():\n    return {}\n",
                        "version_a": "def login():\n    return {'pkce': True}\n",
                        "version_b": "def login():\n    return {'status': 'ok'}\n",
                        "conflict_marked": "<<<<<<< Agent 1\nreturn {'pkce': True}\n=======\nreturn {'status': 'ok'}\n>>>>>>> Agent 2\n",
                        "resolution": None,
                        "resolved_content": None,
                    }
                ]
                comp = comp_engine._build_split_result(
                    agents,
                    demo_conflicts,
                    [{"path": long_path, "content": "# ok", "deleted": False, "size": 4}],
                    "",
                    ["[Agent 1] status=pass", "[Agent 2] status=pass", "[Agent 3] status=fail exit=1"],
                    False,
                    1,
                )
                comp["overall"] = "NEEDS ATTENTION"
                comp["summary"] = "1 merge conflict and 1 failing agent require attention before applying."
                out_tab = "verdict"
                review_status = "Brain reviewing..."
                stage = "Review"
                run_state = "Needs attention"
                final_txt = ""
                demo_undo = {"agent_name": "Agent 4"}
                banner_err = {"agent_id": "agent-3", "agent_name": "Agent 3", "reason": "Verify exited 1: Expected 200 OK on /login, got 401"}

        comp_report = comp_engine.build_comp_report(comp, agents, goal_prompt)
        msgs.append({"id": "m3", "sender": "brain", "text": comp["summary"], "kind": "comp_report", "comp_report": comp_report, "ts": "12:10:42"})
        if final:
            msgs.append({
                "id": "m4",
                "sender": "brain",
                "text": f"Approved for workspace apply. {comp['summary']}",
                "kind": "text",
                "engine": f"Brain (model {long_model})",
                "ts": "12:10:49",
            })

        ctx_items = [
            {"path": "runner.py", "name": "runner.py", "kind": "file", "size": 12400, "approx_tokens": 3100},
            {"path": "ui_static/app.js", "name": "app.js", "kind": "file", "size": 24800, "approx_tokens": 6200},
        ]
        ctx_stats = {"count": 2, "total_size": 37200, "total_tokens": 9300, "budget_tokens": fs_utils.get_context_token_budget(), "over_budget": False}

        opt_state = optimizer.empty_optimizer_state(mode="auto")
        orig_prompt_val = goal_prompt
        plan_obj = {"approved": True, "rows": rows}
        att_pane = "output"

        if optimizer_demo in ("optimizer", "optimizer_questions"):
            self._annotate_plan_rows(rows, None)
            orig_prompt_val = (
                f"Please update our OAuth 2.1 PKCE token refresh flow across {long_path}, "
                "src/api/routes.py, and tests/test_auth_flow.py. Validate S256 verifier hashes "
                "before minting tokens, enforce a 300s refresh token TTL, keep existing /login "
                "JSON response fields backward compatible, and verify with unittest."
            )
            opt_prompt_txt = (
                f"Implement OAuth 2.1 PKCE S256 validation and 300s refresh token TTL across {long_path}, "
                "src/api/routes.py, and tests/test_auth_flow.py while preserving /login response compatibility."
            )
            opt_diff = optimizer.compute_prompt_diff(orig_prompt_val, opt_prompt_txt)
            opt_model_demo = "google/gemini-3.5-flash-lite"
            is_q_demo = optimizer_demo == "optimizer_questions"
            opt_questions = (
                [
                    {
                        "q": "Expire old refresh tokens immediately on rotation or keep a 30s grace window?",
                        "options": ["Expire immediately", "30s grace window", "Configurable TTL"],
                    },
                    {
                        "q": "Enforce PKCE S256 verification on /refresh as well as /login?",
                        "options": ["Both /login and /refresh", "Only /login"],
                    },
                ]
                if is_q_demo
                else []
            )
            opt_state = {
                "status": "done",
                "reason": "",
                "mode": "auto",
                "model": opt_model_demo,
                "engine": f"Optimizer (model {opt_model_demo})",
                "question_round_used": is_q_demo,
                "original_tokens": 1240,
                "optimized_tokens": 610,
                "complexity": "medium",
                "hints": {
                    "reasoning_depth": "medium",
                    "needs_tools_or_research": False,
                    "parallelizable": True,
                    "suggested_sections": 3,
                    "suggested_mode": "split",
                },
                "objective": "Implement OAuth 2.1 PKCE S256 verification and 300s refresh token TTL without breaking /login responses.",
                "constraints": [
                    "Enforce 300s refresh token TTL",
                    "Keep existing /login JSON response fields backward compatible",
                ],
                "assumptions": [
                    "Expire previous refresh tokens immediately on rotation",
                    "Enforce PKCE S256 check on both /login and /refresh",
                ],
                "unresolved": (
                    ["Refresh token revocation grace window not specified."]
                    if is_q_demo
                    else []
                ),
                "questions": opt_questions,
                "answers": {},
                "validation": [
                    "PKCE S256 verifier validated before refresh minting",
                    "Refresh tokens enforce 300s expiry",
                    "tests/test_auth_flow.py integration tests pass",
                ],
                "dropped": [],
                "target_files": [long_path, "src/api/routes.py", "tests/test_auth_flow.py"],
                "verbatim": ["OAuth 2.1", "S256", "300s", "/login", "/refresh", "src/api/routes.py", "tests/test_auth_flow.py"],
                "optimized_prompt": opt_prompt_txt,
                "effective_prompt": opt_prompt_txt,
                "diff": opt_diff,
            }
            for ag in agents:
                ag["status"] = "idle"
                ag["logs"] = []
                ag["log_count"] = 0
                ag["files_changed"] = []
                ag["lines_added"] = 0
                ag["lines_deleted"] = 0
                ag["diff"] = ""
                ag["duration_sec"] = 0.0
                ag["started_at"] = 0.0
                ag["verify_exit_code"] = None
                ag["verify_error"] = ""
                ag["retry_feedback"] = ""
                if is_q_demo:
                    ag["subtask"] = ""
                    ag["assigned"] = False
            goal_prompt = opt_prompt_txt
            msgs = [{"id": "m1", "sender": "user", "text": orig_prompt_val, "kind": "text", "ts": "12:10:01"}]
            if is_q_demo:
                stage = "Clarify"
                run_state = "Clarifying"
                review_status = "Clarifying questions ready"
                plan_obj = None
            else:
                stage = "Plan"
                run_state = "Planning"
                review_status = "Plan ready"
                plan_obj = {"approved": False, "rows": rows}
                msgs.append({"id": "m2", "sender": "brain", "text": "Proposed 3-section Split plan from optimized prompt.", "kind": "text", "engine": f"Brain (model {long_model})", "ts": "12:10:04"})
            comp = None
            comp_report = None
            final_txt = ""
            out_tab = "verdict"
            banner_err = None
            demo_undo = None
            att_pane = "brain"

        if reliability_demo:
            mode = "split"
            stage = "Final"
            run_state = "Needs attention"
            review_status = "Finished with issues"
            plan_obj = {
                "approved": True,
                "is_fallback": True,
                "fallback_reason": "Planner model rate-limited (HTTP 429); generated scoped fallback plan.",
                "omitted_tests_reason": "",
                "rows": rows[:2],
            }
            agents[0].update({
                "status": "retrying",
                "failure_kind": "rate_limit",
                "model": "Auto",
                "model_used": "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
                "attempt": 2,
                "timeout_limit": 240,
                "retry_wait_until": time.time() + 41,
                "retry_next_model": "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
                "verify_exit_code": None,
                "verify_error": "free-tier gemini limit 15 req/min; retry in 41s",
                "attempt_history": [
                    {"attempt": 1, "task_id": "d1a", "model": "google/gemini-3.5-flash-lite", "status": "fail", "failure_kind": "rate_limit", "reason": "HTTP 429 limit 15 req/min", "partial_files": []},
                ],
                "logs": ["[00:01] Calling google/gemini-3.5-flash-lite", "[00:39] HTTP 429 free-tier limit 15 req/min; retry in 41s", "[00:39] Auto-retry switching -> nvidia/nvidia/nemotron-3.5-lightning-30b-a3b"],
                "log_count": 3,
            })
            agents[1].update({
                "status": "timeout",
                "failure_kind": "timeout",
                "model_used": "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
                "attempt": 2,
                "timeout_limit": 180,
                "verify_exit_code": None,
                "verify_error": "Timed out after 180s while still active",
                "partial_work": {"count": 2, "files": ["src/api/routes.py", "src/auth.py"], "deleted": [], "diff_preview": "+def refresh(): pass", "run_id": "demo_rel"},
                "attempt_history": [
                    {"attempt": 1, "task_id": "d2a", "model": "google/gemini-3-flash-preview", "status": "timeout", "failure_kind": "timeout", "reason": "Timed out at 120s", "partial_files": ["src/api/routes.py"]},
                    {"attempt": 2, "task_id": "d2b", "model": "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning", "status": "timeout", "failure_kind": "timeout", "reason": "Timed out after 180s while still active", "partial_files": ["src/api/routes.py", "src/auth.py"]},
                ],
                "suggestions": ["Split this task", "Raise timeout limit (180s)", "Switch to stronger model"],
                "logs": ["[00:01] Resuming attempt 2 (timeout 180s)", "[02:59] Editing src/auth.py...", "[03:00] Timed out after 180s while still active"],
                "log_count": 3,
            })
            agents[2].update({
                "status": "fail",
                "failure_kind": "verify_failed",
                "attempt": 1,
                "verify_exit_code": 1,
                "verify_error": "AssertionError: Expected 200 OK on /login",
                "attempt_history": [
                    {"attempt": 1, "task_id": "d3a", "model": "nvidia/z-ai/glm-5.3-flash", "status": "fail", "failure_kind": "verify_failed", "reason": "AssertionError on /login", "partial_files": []},
                ],
            })
            comp = comp_engine._build_split_result(agents, [], [], "", ["[Integration] Skipped due to agent failures"], False, None)
            comp_report = comp_engine.build_comp_report(comp, agents, goal_prompt)
            final_txt = (
                "### Final Output (Finished with issues)\n\n"
                "**Infrastructure & verification summary**\n\n"
                "- **Agent 1** hit provider `rate_limit`; scheduled switch to `nemotron-3.5-lightning`.\n"
                "- **Agent 2** hit `timeout` at `180s` while still active (`2` partial files saved).\n"
                "- **Agent 3** failed test assertions in `tests/test_auth_flow.py`.\n\n"
                "```python\n# Suggested next step: retry partial work or split subtask\n```\n\n"
                "[View run log](/api/agent/agent-2/log)\n\n"
                "RETRY_AGENT: agent-2 | Raise timeout or retry partial work | tier=reasoning"
            )
            msgs = [
                {"id": "mr1", "sender": "user", "text": goal_prompt, "kind": "text", "ts": "12:10:01"},
                {"id": "mr2", "sender": "brain", "text": "Proposed fallback plan after planner 429.", "kind": "text", "engine": f"local fallback", "ts": "12:10:03"},
                {"id": "mr_cr1", "sender": "brain", "text": "Attempt 1 summary", "kind": "comp_report", "attempt_group": 1, "comp_report": comp_report, "ts": "12:11:10"},
                {"id": "mr_rv1", "sender": "brain", "text": "Attempt 1 saw **rate limit** on Agent 1; switching models cleanly.", "kind": "review", "attempt_group": 1, "engine": f"Brain (model {long_model})", "ts": "12:11:15"},
                {"id": "mr_cr2", "sender": "brain", "text": comp["summary"], "kind": "comp_report", "attempt_group": 2, "comp_report": comp_report, "ts": "12:13:02"},
                {"id": "mr_rv2", "sender": "brain", "text": final_txt, "kind": "review", "attempt_group": 2, "engine": f"Brain (model {long_model})", "ts": "12:13:06"},
            ]
            out_tab = "final"
            banner_err = {"agent_id": "agent-2", "agent_name": "Agent 2", "reason": "Timed out after 180s while still active", "tier": "reasoning"}
            demo_undo = None
            att_pane = "output"

        return {
            "run_id": "demo0001",
            "project_name": self.cwd.name,
            "cwd": str(self.cwd),
            "is_git_repo": True,
            "run_state": run_state,
            "run_started_at": time.time() - 42,
            "limits": safety.runtime_limits(runner.load_config()),
            "comp_mode": mode,
            "auto_approve": False,
            "auto_retry": False,
            "max_retries": safety.runtime_limits(runner.load_config())["max_retries"],
            "callback_errors": 0,
            "optimizer_mode": "auto",
            "optimizer_model": "auto",
            "timeout_defaults": failover.resolve_timeouts(),
            "resume_partial": "ask",
            "approved_paid_providers": [],
            "retry_config": failover.get_retry_config(),
            "cooldowns": {"google/gemini-3.5-flash-lite": {"remaining_sec": 41, "kind": "rate_limit"}} if reliability_demo else {},
            "brain": {
                "adapter_pref": "auto",
                "model": long_model,
                "stage": stage,
                "review_status": review_status,
                "review_error": "",
                "messages": msgs,
                "choice_chips": [],
                "context_files": ctx_items,
                "context_stats": ctx_stats,
                "plan": plan_obj,
                "original_prompt": orig_prompt_val,
                "active_prompt": goal_prompt,
                "optimizer": opt_state,
                "link": self._antigravity.check_link(str(self.cwd)),
            },
            "agents": agents,
            "comp_result": comp,
            "comp_report": comp_report,
            "output": {
                "active_tab": out_tab,
                "final_text": final_txt,
                "verdict": comp["summary"] if comp else "Run not executed yet.",
                "diff": (comp.get("diff") or "") if comp else "",
                "verify_log": (comp.get("verify_log") or "") if comp else "",
                "staged_files": (comp.get("staged_files") or []) if comp else [],
                "staged_unverified": bool(comp.get("staged_unverified", False)) if comp else False,
                "apply_files": ([s["path"] for s in (comp.get("staged_files") or [])] or [long_path, "src/api/routes.py", "tests/test_auth_flow.py"]) if comp else [],
                "applied": False,
            },
            "attention_pane": att_pane,
            "banner_error": banner_err,
            "projects": _discover_projects(self.cwd),
            "models": model_config.list_models(refresh=False),
            "demo": True,
            "demo_final": bool(final),
            "demo_undo": demo_undo,
        }

    def get_state(self, refresh_link: bool = False) -> dict:
        with self._lock:
            if refresh_link or self._state["brain"]["link"].get("reason") == "Checking...":
                self._active_adapter(allow_cached=not refresh_link)
            else:
                self._active_adapter(allow_cached=True)
            snap = snapshot(self._state)
            now = time.time()
            for a in snap["agents"]:
                if a.get("status") == "running" and a.get("started_at"):
                    a["duration_sec"] = round(max(0.0, now - float(a["started_at"])), 1)
            snap["projects"] = _discover_projects(self.cwd)
            snap["models"] = model_config.list_models(refresh=False)
            snap["undo_available"] = bool(self._undo_stack)
            snap["retry_config"] = failover.get_retry_config()
            snap["cooldowns"] = failover.all_cooldowns()
            if snap["brain"].get("plan") and snap["brain"]["plan"].get("rows"):
                self._annotate_plan_rows(snap["brain"]["plan"]["rows"], snap.get("approved_verify_cmds"))
            return snap

    def _annotate_plan_rows(self, rows: list[dict], approved_cmds: list[str] | None = None) -> None:
        cfg = runner.load_config()
        extra = cfg.get("verify_allowlist")
        for r in rows:
            chk = safety.check_verify_command(str(r.get("verify_cmd") or ""), approved_cmds=approved_cmds, extra_allowlist=extra)
            r["verify_needs_approval"] = bool(chk.get("needs_approval"))
            r["verify_reason"] = chk.get("reason") or ""

    def _add_message(
        self,
        sender: str,
        text: str,
        kind: str = "text",
        extra: dict | None = None,
        engine: str = "",
        dedupe_group: int | None = None,
    ) -> dict:
        msg = {
            "id": uuid.uuid4().hex[:8],
            "sender": sender,
            "text": brain_adapter.redact_secrets(text),
            "kind": kind,
            "engine": engine,
            "ts": _now_iso(),
        }
        if extra:
            msg.update(extra)
        with self._lock:
            msgs = list(self._state["brain"]["messages"])
            if dedupe_group is not None and kind in ("comp_report", "review"):
                msgs = [
                    m for m in msgs
                    if not (m.get("kind") == kind and int(m.get("attempt_group") or 0) == int(dedupe_group))
                ]
            msgs.append(msg)
            self._state["brain"]["messages"] = msgs[-60:]
            link_snap = dict(self._state["brain"]["link"])
            self._persist()
        self._emit("brain.message", {"message": msg, "link": link_snap})
        return msg

    def check_controller_tab(self, tab_id: str | None) -> None:
        tid = (tab_id or "").strip()
        if not tid:
            return
        with self._lock:
            active_run = self._state.get("run_state") in ("Clarifying", "Planning", "Running", "Comparing")
            owner = (self._state.get("controller_tab_id") or "").strip()
            if active_run and owner and owner != tid:
                raise PermissionError("This workspace is controlled by another tab")

    def set_project(self, path_str: str, tab_id: str | None = None) -> dict:
        self.check_controller_tab(tab_id)
        info = fs_utils.validate_directory(path_str)
        if not info["exists"] or not info["is_dir"] or not info["readable"]:
            raise ValueError(info.get("error") or "Selected workspace directory is invalid or unreadable")
        target = Path(info["path"])
        other = safety.is_locked_by_other(target)
        if other:
            raise ValueError(
                f"Another agent-orch server holds {target} (pid={other.get('pid')}, port={other.get('port')})"
            )
        fs_utils.add_recent_project(APP_ROOT, str(target))
        old_cwd = self.cwd
        old_owned = self._owns_lock
        with self._lock:
            safety.acquire_server_lock(target)
            if old_owned and old_cwd != target:
                safety.release_server_lock(old_cwd)
            self._owns_lock = True
            self.cwd = target
            safety.kill_stale_pids(self.cwd)
            sandbox.cleanup_orphaned_worktrees(self.cwd, require_lock=True)
            self._state = self._load_or_init()
            self._state["is_git_repo"] = info["is_git_repo"]
            self._active_adapter(allow_cached=False)
            self._persist()
        self._emit_run_state()
        return self.get_state()

    def init_project_git(self, path_str: str) -> dict:
        info = fs_utils.init_git_repo(path_str)
        with self._lock:
            if Path(info["path"]) == self.cwd:
                self._state["is_git_repo"] = True
                self._persist()
        self._emit_run_state()
        return {"directory": info, "state": self.get_state()}

    def remove_recent_project(self, path_str: str) -> dict:
        rec = fs_utils.remove_recent_project(APP_ROOT, path_str)
        return {"recent": rec, "projects": _discover_projects(self.cwd)}

    def _refresh_context_stats(self) -> None:
        items = self._state["brain"].get("context_files") or []
        lim = int((self._state.get("limits") or {}).get("max_context_tokens") or fs_utils.get_context_token_budget())
        _, stats = fs_utils.read_context_snippets(self.cwd, items, redact_fn=brain_adapter.redact_secrets, budget_tokens=lim)
        self._state["brain"]["context_stats"] = stats

    def clear_attachments(self) -> dict:
        att_root = (self.cwd / ".orch" / "attachments").resolve()
        if att_root.is_dir():
            sandbox._rmtree_win(att_root)
        with self._lock:
            self._state["brain"]["context_files"] = []
            self._refresh_context_stats()
            ctx_snap = []
            stats_snap = dict(self._state["brain"]["context_stats"])
            self._persist()
        self._emit("context.updated", {"context_files": ctx_snap, "context_stats": stats_snap})
        return self.get_state()

    def attach_context(self, paths: list[str]) -> dict:
        added: list[dict] = []
        for raw_p in paths:
            info = fs_utils.inspect_context_item(self.cwd, raw_p)
            added.append(info)
        with self._lock:
            cur = list(self._state["brain"].get("context_files") or [])
            by_path = {c["path"]: c for c in cur}
            for item in added:
                by_path[item["path"]] = item
            self._state["brain"]["context_files"] = list(by_path.values())
            self._refresh_context_stats()
            ctx_snap = list(self._state["brain"]["context_files"])
            stats_snap = dict(self._state["brain"]["context_stats"])
            self._persist()
        self._emit("context.updated", {"context_files": ctx_snap, "context_stats": stats_snap})
        return self.get_state()

    def detach_context(self, path_str: str) -> dict:
        norm = (path_str or "").replace("\\", "/").strip()
        while norm.startswith("./"):
            norm = norm[2:]
        with self._lock:
            self._state["brain"]["context_files"] = [
                c for c in (self._state["brain"].get("context_files") or []) if c.get("path") != norm
            ]
            self._refresh_context_stats()
            ctx_snap = list(self._state["brain"]["context_files"])
            stats_snap = dict(self._state["brain"]["context_stats"])
            self._persist()
        self._emit("context.updated", {"context_files": ctx_snap, "context_stats": stats_snap})
        return self.get_state()

    def upload_attachment(self, filename: str, data: bytes) -> dict:
        with self._lock:
            sess_id = self._state.get("run_id") or "default"
        info = fs_utils.save_attachment(self.cwd, sess_id, filename, data)
        with self._lock:
            cur = list(self._state["brain"].get("context_files") or [])
            by_path = {c["path"]: c for c in cur}
            by_path[info["path"]] = info
            self._state["brain"]["context_files"] = list(by_path.values())
            self._refresh_context_stats()
            ctx_snap = list(self._state["brain"]["context_files"])
            stats_snap = dict(self._state["brain"]["context_stats"])
            self._persist()
        self._emit("context.updated", {"context_files": ctx_snap, "context_stats": stats_snap})
        return {"attachment": info, "state": self.get_state()}

    def set_brain_config(
        self,
        mode: str | None = None,
        model: str | None = None,
        simulate_unlink: bool | None = None,
        auto_retry: bool | None = None,
        max_retries: int | None = None,
        auto_approve: bool | None = None,
        optimizer_mode: str | None = None,
        optimizer_model: str | None = None,
        timeouts: dict | None = None,
        idle_timeout_sec: int | None = None,
        resume_partial: str | None = None,
        approve_paid_provider: str | None = None,
        tab_id: str | None = None,
    ) -> dict:
        self.check_controller_tab(tab_id)
        banner_msg = None
        with self._lock:
            if mode in ("auto", "antigravity", "standalone"):
                self._state["brain"]["adapter_pref"] = mode
            if model and model.strip():
                self._state["brain"]["model"] = model.strip()
                model_config.set_tiers(brain=model.strip())
            if simulate_unlink is not None:
                self._antigravity.force_unlink = bool(simulate_unlink)
            if auto_retry is not None:
                self._state["auto_retry"] = bool(auto_retry)
            if auto_approve is not None:
                self._state["auto_approve"] = bool(auto_approve)
            if max_retries is not None:
                self._state["max_retries"] = max(0, min(5, int(max_retries)))
            if optimizer_mode is not None:
                om = str(optimizer_mode).strip().lower()
                if om not in ("off", "auto", "always"):
                    raise ValueError(f"Unsupported optimizer_mode: {optimizer_mode}")
                self._state["optimizer_mode"] = om
                if isinstance(self._state["brain"].get("optimizer"), dict):
                    self._state["brain"]["optimizer"]["mode"] = om
            if optimizer_model is not None:
                om_mod = str(optimizer_model).strip() or "auto"
                self._state["optimizer_model"] = om_mod
                if om_mod != "auto":
                    model_config.set_tiers(optimizer=om_mod)
            if timeouts is not None or idle_timeout_sec is not None:
                if timeouts is not None and not isinstance(timeouts, dict):
                    raise ValueError("timeouts must be an object")
                cur_td = dict(self._state.get("timeout_defaults") or failover.resolve_timeouts())
                if isinstance(timeouts, dict):
                    for k in ("fast", "reasoning", "brain", "optimizer", "idle_timeout_sec"):
                        if k in timeouts and timeouts[k] is not None:
                            val = failover.validate_timeout_override(timeouts[k])
                            if val is None:
                                raise ValueError(f"Timeout default {k} cannot be empty")
                            cur_td[k] = val
                if idle_timeout_sec is not None:
                    iv = int(idle_timeout_sec)
                    if iv < 0 or iv > 1800:
                        raise ValueError("idle_timeout_sec must be between 0 and 1800")
                    cur_td["idle_timeout_sec"] = iv
                self._state["timeout_defaults"] = failover.resolve_timeouts(overrides=cur_td)
            if resume_partial is not None:
                rp = str(resume_partial).strip().lower()
                if rp not in ("ask", "never", "auto"):
                    raise ValueError(f"Unsupported resume_partial policy: {resume_partial}")
                self._state["resume_partial"] = rp
            if approve_paid_provider and str(approve_paid_provider).strip():
                prov = str(approve_paid_provider).strip().lower()
                lst = list(self._state.get("approved_paid_providers") or [])
                if prov not in lst:
                    lst.append(prov)
                self._state["approved_paid_providers"] = lst
            _, link = self._active_adapter(allow_cached=False)
            if link.get("fallback") and mode != "standalone":
                banner_msg = f"Antigravity link unavailable ({link.get('reason')}). Switched to Standalone Brain ({self._state['brain']['model']})."
            self._persist()
        if banner_msg:
            self._add_message("system", banner_msg, kind="banner")
        self._emit_run_state()
        return self.get_state()

    def reopen_plan(self, tab_id: str | None = None) -> dict:
        self.check_controller_tab(tab_id)
        with self._lock:
            if self._state.get("run_state") in ("Clarifying", "Planning", "Running", "Comparing"):
                raise ValueError("Cannot edit plan while a run is active")
            plan = self._state["brain"].get("plan")
            if not plan:
                raise ValueError("No plan to edit")
            plan["approved"] = False
            self._state["brain"]["stage"] = "Plan"
            self._state["brain"]["review_status"] = "Editing plan"
            self._state["run_state"] = "Planning"
            self._persist()
            plan_snap = json.loads(json.dumps(plan))
        self._emit("plan.updated", {"plan": plan_snap, "choice_chips": []})
        self._emit_run_state()
        return self.get_state()

    def handoff_to_antigravity(self) -> dict:
        with self._lock:
            prompt = self._state["brain"].get("active_prompt") or "Review current agent-orch run"
            comp = self._state.get("comp_result") or {}
            pkg = {
                "cwd": str(self.cwd),
                "prompt": prompt,
                "mode": self._state.get("comp_mode", "split"),
                "verdict": comp.get("summary") or "Pending",
                "context_files": [c.get("path") for c in (self._state["brain"].get("context_files") or [])],
                "comp_report": self._state.get("comp_report"),
            }
        res = self._antigravity.handoff_conversation(f"agent-orch: {prompt[:40]}", pkg)
        if res.get("ok"):
            self._add_message(
                "brain",
                f"Sent to Antigravity; the reply appears in the IDE, not here (conversation {res.get('conversation_id')}).",
                kind="info",
                engine="Antigravity",
            )
        else:
            with self._lock:
                self._antigravity.force_unlink = True
                self._active_adapter(allow_cached=False)
            self._add_message("system", f"Antigravity handoff failed ({res.get('error')}); staying in Standalone Brain.", kind="banner")
            self._emit_run_state()
        return res

    def add_agent(self, slot: int | None = None) -> dict:
        with self._lock:
            agents = self._state["agents"]
            used_slots = {int(a.get("slot") or 0) for a in agents}
            if slot and slot in (1, 2, 3) and slot not in used_slots:
                chosen_slot = slot
            else:
                chosen_slot = next((s for s in (1, 2, 3) if s not in used_slots), None)
                if chosen_slot is None:
                    chosen_slot = max([0, *used_slots]) + 1
            existing_ids = {a["id"] for a in agents}
            cand_id = f"agent-{chosen_slot}"
            aid = cand_id if cand_id not in existing_ids else f"agent-{uuid.uuid4().hex[:6]}"
            agent = _default_agent(chosen_slot, agent_id=aid)
            agents.append(agent)
            agents.sort(key=lambda x: int(x.get("slot") or x.get("index") or 99))
            self._persist()
            ag_snap = _strip_transient_agent(agent)
        self._emit("agent.update", {"agent": ag_snap})
        return ag_snap

    def rename_agent(self, agent_id: str, name: str) -> dict | None:
        clean = (name or "").strip()[:32]
        if not clean:
            raise ValueError("Agent name cannot be empty")
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                return None
            a["name"] = clean
            self._persist()
            ag_snap = _strip_transient_agent(a)
        self._emit("agent.update", {"agent": ag_snap})
        return ag_snap

    def set_agent_model(self, agent_id: str, model: str, immediate: bool = False) -> dict | None:
        clean_m = model.strip() or "Auto"
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                return None
            a["model"] = clean_m
            if a.get("status") == "retrying" or immediate:
                a["retry_next_model"] = "" if clean_m == "Auto" else clean_m
            if self._state["brain"].get("plan"):
                for r in self._state["brain"]["plan"].get("rows") or []:
                    if r.get("agent_id") == agent_id:
                        r["model"] = a["model"]
            if immediate and (sw := self._switch_events.get(agent_id)):
                sw.set()
            self._persist()
            ag_snap = _strip_transient_agent(a)
        self._emit("agent.update", {"agent": ag_snap})
        return ag_snap

    def set_agent_timeout(self, agent_id: str, timeout_sec, tab_id: str | None = None) -> dict | None:
        self.check_controller_tab(tab_id)
        t_val = failover.validate_timeout_override(timeout_sec)
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                return None
            a["timeout_override"] = t_val
            self._persist()
            ag_snap = _strip_transient_agent(a)
        self._emit("agent.update", {"agent": ag_snap})
        return ag_snap

    def set_agent_subtask(self, agent_id: str, subtask: str | None = None, title: str | None = None) -> dict | None:
        plan_snap = None
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a or a.get("status") == "running":
                return None
            if subtask is not None:
                a["subtask"] = subtask
            if title is not None and title.strip():
                a["role"] = title.strip()[:24]
            plan = self._state["brain"].get("plan")
            if plan and plan.get("rows"):
                for r in plan["rows"]:
                    if r.get("agent_id") == agent_id:
                        if subtask is not None:
                            r["subtask"] = a["subtask"]
                        if title is not None and title.strip():
                            r["role"] = a["role"]
                plan_snap = json.loads(json.dumps(plan))
            self._persist()
            ag_snap = _strip_transient_agent(a)
        self._emit("agent.update", {"agent": ag_snap})
        if plan_snap:
            self._emit("plan.updated", {"plan": plan_snap})
        return ag_snap

    def approve_verify_command(self, command: str) -> dict:
        cmd = (command or "").strip()
        if not cmd:
            raise ValueError("Command cannot be empty")
        with self._lock:
            approved = list(self._state.get("approved_verify_cmds") or [])
            if cmd not in approved:
                approved.append(cmd)
            self._state["approved_verify_cmds"] = approved
            plan = self._state["brain"].get("plan")
            if plan and plan.get("rows"):
                self._annotate_plan_rows(plan["rows"], approved)
                plan_snap = json.loads(json.dumps(plan))
            else:
                plan_snap = None
            self._persist()
        if plan_snap:
            self._emit("plan.updated", {"plan": plan_snap})
        return self.get_state()

    def set_agent_verify_cmd(self, agent_id: str, verify_cmd: str) -> dict | None:
        cmd = (verify_cmd or "").strip()
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a or a.get("status") == "running":
                return None
            a["verify_cmd"] = cmd
            plan = self._state["brain"].get("plan")
            plan_snap = None
            if plan and plan.get("rows"):
                for r in plan["rows"]:
                    if r.get("agent_id") == agent_id:
                        r["verify_cmd"] = cmd
                self._annotate_plan_rows(plan["rows"], self._state.get("approved_verify_cmds"))
                plan_snap = json.loads(json.dumps(plan))
            self._persist()
            ag_snap = _strip_transient_agent(a)
        self._emit("agent.update", {"agent": ag_snap})
        if plan_snap:
            self._emit("plan.updated", {"plan": plan_snap})
        return ag_snap

    def set_agent_scope(self, agent_id: str, target_files: list[str]) -> dict | None:
        validated: list[str] = []
        for raw_p in target_files:
            clean = str(raw_p or "").replace("\\", "/").strip()
            while clean.startswith("./"):
                clean = clean[2:]
            if not clean:
                continue
            fs_utils.resolve_safe_path(self.cwd, clean)
            if clean not in validated:
                validated.append(clean)
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                return None
            a["target_files"] = validated
            if self._state["brain"].get("plan"):
                for r in self._state["brain"]["plan"].get("rows") or []:
                    if r.get("agent_id") == agent_id:
                        r["target_files"] = list(validated)
            self._persist()
            ag_snap = _strip_transient_agent(a)
        self._emit("agent.update", {"agent": ag_snap})
        return ag_snap

    def remove_agent(self, agent_id: str) -> dict:
        sb_to_clean: sandbox.Sandbox | None = None
        cancel_ev: threading.Event | None = None
        with self._lock:
            agents = self._state["agents"]
            idx = next((i for i, a in enumerate(agents) if a["id"] == agent_id), -1)
            if idx < 0:
                raise ValueError(f"Unknown agent {agent_id}")
            if len(agents) <= 1:
                raise ValueError("Cannot remove the last remaining agent")

            target = agents[idx]
            was_running = target.get("status") == "running"
            cancel_ev = self._cancel_events.get(agent_id)
            sb_to_clean = self._active_sandboxes.pop(agent_id, None)

            # Save undo snapshot
            removed_deps = list(target.get("depends_on") or [])
            plan = self._state["brain"].get("plan")
            plan_assignments: list[dict] = []
            plan_deps_before: dict[str, list[str]] = {}
            agent_deps_before: dict[str, list[str]] = {}

            if plan and plan.get("rows"):
                for r_idx, row in enumerate(plan["rows"]):
                    rid = row.get("id") or f"row-{r_idx}"
                    plan_deps_before[rid] = list(row.get("depends_on") or [])
                    if row.get("agent_id") == agent_id:
                        plan_assignments.append({"row_index": r_idx, "row_id": rid, "agent_id": agent_id})
                        row["agent_id"] = ""

                # Re-point DAG dependents in plan rows
                removed_row_ids = {p["row_id"] for p in plan_assignments} | {agent_id}
                for row in plan["rows"]:
                    deps = list(row.get("depends_on") or [])
                    if any(d in removed_row_ids for d in deps):
                        new_deps: list[str] = []
                        for d in deps:
                            if d in removed_row_ids:
                                for rep in removed_deps:
                                    if rep != row.get("id") and rep != row.get("agent_id") and rep not in new_deps:
                                        new_deps.append(rep)
                            elif d not in new_deps:
                                new_deps.append(d)
                        row["depends_on"] = new_deps

            for other in agents:
                if other["id"] == agent_id:
                    continue
                agent_deps_before[other["id"]] = list(other.get("depends_on") or [])
                if agent_id in (other.get("depends_on") or []):
                    new_deps = []
                    for d in other.get("depends_on") or []:
                        if d == agent_id:
                            for rep in removed_deps:
                                if rep != other["id"] and rep not in new_deps:
                                    new_deps.append(rep)
                        elif d not in new_deps:
                            new_deps.append(d)
                    other["depends_on"] = new_deps

            undo_entry = {
                "agent": json.loads(json.dumps(target)),
                "index": idx,
                "plan_assignments": plan_assignments,
                "plan_deps_before": plan_deps_before,
                "agent_deps_before": agent_deps_before,
                "was_running": was_running,
                "ts": time.time(),
            }
            if was_running:
                undo_entry["agent"]["status"] = "stopped"
                undo_entry["agent"]["verify_error"] = "Stopped and removed by user"
            self._undo_stack.append(undo_entry)
            self._undo_stack = self._undo_stack[-5:]

            agents.pop(idx)
            plan_snap = json.loads(json.dumps(plan)) if plan else None
            slot_removed = target.get("slot")
            self._persist()

        if cancel_ev:
            cancel_ev.set()
            # Give worker thread a moment to kill subprocess before removing worktree
            time.sleep(0.2)
        if sb_to_clean:
            sb_to_clean.cleanup(delete_branch=True)

        self._emit("agent.removed", {"agent_id": agent_id, "slot": slot_removed, "undo_available": True})
        self._emit("plan.updated", {"plan": plan_snap})
        return {"removed": agent_id, "undo_available": True, "state": self.get_state()}

    def restore_agent(self, agent_id: str | None = None) -> dict:
        with self._lock:
            if not self._undo_stack:
                raise ValueError("Nothing to undo")
            entry = None
            if agent_id:
                for i in range(len(self._undo_stack) - 1, -1, -1):
                    if self._undo_stack[i]["agent"]["id"] == agent_id:
                        entry = self._undo_stack.pop(i)
                        break
            if entry is None:
                entry = self._undo_stack.pop()

            restored = entry["agent"]
            agents = self._state["agents"]
            if any(a["id"] == restored["id"] for a in agents):
                restored["id"] = f"agent-{uuid.uuid4().hex[:6]}"
            used_slots = {int(a.get("slot") or 0) for a in agents}
            if int(restored.get("slot") or 0) in used_slots:
                restored["slot"] = next((s for s in (1, 2, 3) if s not in used_slots), max([0, *used_slots]) + 1)
            agents.append(restored)
            agents.sort(key=lambda x: int(x.get("slot") or x.get("index") or 99))

            plan = self._state["brain"].get("plan")
            if plan and plan.get("rows"):
                for assign in entry.get("plan_assignments") or []:
                    r_idx = assign.get("row_index", -1)
                    if 0 <= r_idx < len(plan["rows"]) and not plan["rows"][r_idx].get("agent_id"):
                        plan["rows"][r_idx]["agent_id"] = restored["id"]
                for row in plan["rows"]:
                    rid = row.get("id")
                    if rid in (entry.get("plan_deps_before") or {}):
                        row["depends_on"] = list(entry["plan_deps_before"][rid])

            for other in agents:
                if other["id"] in (entry.get("agent_deps_before") or {}):
                    other["depends_on"] = list(entry["agent_deps_before"][other["id"]])

            plan_snap = json.loads(json.dumps(plan)) if plan else None
            ag_snap = _strip_transient_agent(restored)
            self._persist()

        self._emit("agent.update", {"agent": ag_snap})
        self._emit("plan.updated", {"plan": plan_snap})
        return {"restored": ag_snap, "state": self.get_state()}

    def fix_plan_overlap(self, kind: str, agent_a: str, agent_b: str) -> dict:
        with self._lock:
            plan = self._state["brain"].get("plan")
            if not plan or not plan.get("rows"):
                raise ValueError("No proposed plan to update")
            rows = plan["rows"]
            ra = next((r for r in rows if r.get("agent_id") == agent_a), None)
            rb = next((r for r in rows if r.get("agent_id") == agent_b), None)
            if not ra or not rb:
                raise ValueError("Target plan rows not found")
            if kind == "sequence":
                deps = list(rb.get("depends_on") or [])
                if agent_a not in deps:
                    deps.append(agent_a)
                rb["depends_on"] = deps
            elif kind == "merge":
                ra["subtask"] = f"{ra.get('subtask', '')}\n{rb.get('subtask', '')}".strip()
                tfiles = list(ra.get("target_files") or [])
                for f in rb.get("target_files") or []:
                    if f not in tfiles:
                        tfiles.append(f)
                ra["target_files"] = tfiles
                if rb.get("verify_cmd") and rb["verify_cmd"] not in (ra.get("verify_cmd") or ""):
                    ra["verify_cmd"] = f"{ra.get('verify_cmd')}\n{rb['verify_cmd']}".strip()
                rows[:] = [r for r in rows if r is not rb]
                for r in rows:
                    r["depends_on"] = [agent_a if d == agent_b else d for d in (r.get("depends_on") or []) if d != r.get("agent_id")]
            else:
                raise ValueError(f"Unknown overlap fix: {kind}")
            plan_snap = json.loads(json.dumps(plan))
            self._persist()
        self._emit("plan.updated", {"plan": plan_snap})
        return self.get_state()

    def set_comp_mode(self, mode: str, select_winner: str | None = None) -> dict:
        should_review = False
        with self._lock:
            if mode in ("split", "race"):
                self._state["comp_mode"] = mode
            if select_winner and self._state.get("comp_result") and self._state["comp_mode"] == "race":
                agents_for_cmp = [dict(a, snapshots=self._agent_snapshots.get(a["id"], {})) for a in self._state["agents"]]
                comp = comp_engine.compare_race(str(self.cwd), agents_for_cmp, winner_id=select_winner, run_id=self._state.get("run_id") or "")
                prompt = self._state["brain"].get("active_prompt") or ""
                comp_report = comp_engine.build_comp_report(comp, agents_for_cmp, prompt)
                self._state["comp_result"] = comp
                self._state["comp_report"] = comp_report
                self._state["output"]["verdict"] = comp["summary"]
                self._state["output"]["diff"] = comp.get("diff") or ""
                self._state["output"]["staged_unverified"] = bool(comp.get("staged_unverified", False))
                self._state["output"]["staged_files"] = [
                    {"path": f["path"], "size": f["size"], "deleted": f.get("deleted", False), "verified": bool(f.get("verified", True))}
                    for f in comp.get("staged_files") or []
                ]
                self._state["output"]["apply_files"] = [f["path"] for f in comp.get("staged_files") or []]
                self._state["output"]["applied"] = False
                self._persist()
                comp_snap = json.loads(json.dumps(comp))
                rep_snap = json.loads(json.dumps(comp_report))
                should_review = True
        if should_review:
            self._emit("comp.result", {"comp_result": comp_snap, "comp_report": rep_snap, "output_tab": "verdict"})
            self._run_brain_review_sequence()
        else:
            with self._lock:
                self._persist()
        return self.get_state()

    def _run_planner_worker(
        self,
        planner_prompt: str,
        run_id_guard: str,
        adapter,
        comp_mode: str,
        agents_snap: list[dict],
        brain_model: str,
        ctx_snap: list[dict],
        opt_hints: dict | None = None,
    ) -> None:
        with self._lock:
            if self._state.get("run_id") != run_id_guard or self._global_cancel.is_set():
                return
            t_defs = dict(self._state.get("timeout_defaults") or failover.resolve_timeouts())
            paid_ok = list(self._state.get("approved_paid_providers") or [])
        res = _call_compat(
            adapter.plan_prompt,
            planner_prompt,
            str(self.cwd),
            comp_mode,
            agents_snap,
            brain_model,
            required={"context_items": ctx_snap, "optimizer_hints": opt_hints},
            optional={"timeout_override": t_defs.get("brain"), "approved_paid": paid_ok},
        )
        kind = res.get("kind")
        with self._lock:
            if self._state.get("run_id") != run_id_guard or self._global_cancel.is_set():
                return
            self._active_adapter(allow_cached=True)
            if kind == "trivial":
                self._state["run_state"] = "Idle"
                self._state["brain"]["stage"] = "Clarify"
                self._state["brain"]["review_status"] = "Idle"
                self._state["brain"]["plan"] = None
                self._state["attention_pane"] = ""
                self._persist()
                msg_txt = res.get("message") or ""
                auto = False
            elif kind == "clarify":
                self._state["run_state"] = "Clarifying"
                self._state["brain"]["stage"] = "Clarify"
                self._state["brain"]["review_status"] = "Clarifying..."
                self._state["brain"]["choice_chips"] = res.get("chips") or []
                self._state["brain"]["plan"] = None
                self._state["attention_pane"] = "brain"
                self._persist()
                msg_txt = res.get("message") or "Choose how to proceed:"
                chips_snap = list(self._state["brain"]["choice_chips"])
                auto = False
            else:
                rows = res.get("rows") or []
                is_fb = bool(res.get("is_fallback"))
                self._annotate_plan_rows(rows, self._state.get("approved_verify_cmds"))
                self._state["brain"]["plan"] = {
                    "rows": rows,
                    "approved": False,
                    "is_fallback": is_fb,
                    "fallback_reason": str(res.get("fallback_reason") or ""),
                    "omitted_tests_reason": str(res.get("omitted_tests_reason") or ""),
                }
                self._state["brain"]["stage"] = "Plan"
                self._state["brain"]["review_status"] = "Fallback plan ready (review before running)" if is_fb else "Plan ready"
                self._state["run_state"] = "Planning"
                self._state["attention_pane"] = "brain"
                auto = bool(self._state.get("auto_approve")) and not is_fb
                plan_snap = json.loads(json.dumps(self._state["brain"]["plan"]))
                msg_txt = res.get("message") or "Plan ready. Review sections or click Approve & run."
                self._persist()

        eng_label = str(res.get("engine") or "local fallback")
        self._add_message("brain", msg_txt, engine=eng_label)
        if kind == "clarify":
            self._emit("plan.proposed", {"plan": None, "choice_chips": chips_snap})
        elif kind not in ("trivial", "clarify"):
            self._emit("plan.proposed", {"plan": plan_snap, "choice_chips": []})
        self._emit_run_state()
        if auto:
            self.approve_plan()

    def retry_planning(self, tab_id: str | None = None) -> dict:
        self.check_controller_tab(tab_id)
        with self._lock:
            if self._state.get("run_state") in ("Running", "Comparing"):
                raise ValueError("Cannot retry planning while agents are running")
            prompt = (self._state["brain"].get("active_prompt") or self._state["brain"].get("original_prompt") or "").strip()
            if not prompt:
                raise ValueError("No task prompt available to plan")
            if (tab_id or "").strip():
                self._state["controller_tab_id"] = str(tab_id).strip()
            self._global_cancel.clear()
            run_id_guard = self._state["run_id"]
            adapter, _ = self._active_adapter(allow_cached=False)
            comp_mode = self._state["comp_mode"]
            agents_snap = json.loads(json.dumps(self._state["agents"]))
            brain_model = self._state["brain"]["model"]
            ctx_snap = json.loads(json.dumps(self._state["brain"].get("context_files") or []))
            opt_hints = dict((self._state["brain"].get("optimizer") or {}).get("hints") or {})
            self._state["brain"]["plan"] = None
            self._state["brain"]["stage"] = "Plan"
            self._state["brain"]["review_status"] = "Retrying planner..."
            self._state["run_state"] = "Planning"
            self._persist()
        self._emit_run_state()
        resp = self.get_state()
        self._start_thread(
            target=self._run_planner_worker,
            args=(prompt, run_id_guard, adapter, comp_mode, agents_snap, brain_model, ctx_snap, opt_hints),
            name="planner-retry",
        )
        return resp

    def submit_task(
        self,
        prompt: str,
        auto_approve: bool | None = None,
        tab_id: str | None = None,
        optimize: bool | str | None = None,
    ) -> dict:
        self.check_controller_tab(tab_id)
        text = (prompt or "").strip()
        if not text:
            raise ValueError("Prompt cannot be empty")
        with self._lock:
            self._global_cancel.clear()
            if auto_approve is not None:
                self._state["auto_approve"] = bool(auto_approve)
            if (tab_id or "").strip():
                self._state["controller_tab_id"] = str(tab_id).strip()
            if isinstance(optimize, bool):
                eff_opt_mode = "always" if optimize else "off"
            elif isinstance(optimize, str) and optimize.strip().lower() in ("off", "auto", "always"):
                eff_opt_mode = optimize.strip().lower()
            else:
                eff_opt_mode = str(self._state.get("optimizer_mode") or model_config.optimizer_config()["mode"])
            opt_model_pref = str(self._state.get("optimizer_model") or model_config.optimizer_config()["model"])
            self._state["run_id"] = uuid.uuid4().hex[:8]
            run_id_guard = self._state["run_id"]
            sandbox.cleanup_partial_work(self.cwd)
            self._state["run_started_at"] = time.time()
            self._total_timeout_reason = ""
            self._state["retry_counts"] = {}
            self._state["run_state"] = "Clarifying"
            self._state["banner_error"] = None
            self._state["attention_pane"] = "brain"
            self._state["brain"]["stage"] = "Clarify"
            self._state["brain"]["review_status"] = "Planning..."
            self._state["brain"]["review_error"] = ""
            self._state["brain"]["choice_chips"] = []
            self._state["brain"]["plan"] = None
            safe_orig = redact.redact_secrets(text)
            self._state["brain"]["original_prompt"] = safe_orig
            self._state["brain"]["active_prompt"] = safe_orig
            self._state["brain"]["optimizer"] = optimizer.empty_optimizer_state(mode=eff_opt_mode)
            adapter, _ = self._active_adapter(allow_cached=False)
            comp_mode = self._state["comp_mode"]
            agents_snap = json.loads(json.dumps(self._state["agents"]))
            brain_model = self._state["brain"]["model"]
            ctx_snap = json.loads(json.dumps(self._state["brain"].get("context_files") or []))
            self._persist()
        self._add_message("user", text)
        self._emit_run_state()

        def _clarify_and_plan() -> None:
            # Step 1: Trivial/greeting fast path runs first without calling optimizer
            fast = self._standalone._classify_fast_path(text, str(self.cwd))
            if fast and (fast.get("kind") == "trivial" or eff_opt_mode != "always"):
                opt_skip = optimizer._failure_state(safe_orig, eff_opt_mode, "", "Optimizer skipped: fast path", status="skipped")
                with self._lock:
                    if self._state.get("run_id") != run_id_guard or self._global_cancel.is_set():
                        return
                    self._state["brain"]["optimizer"] = opt_skip
                    self._persist()
                self._emit("optimizer.done", {"optimizer": opt_skip, "run_id": run_id_guard, "original_prompt": safe_orig})
                self._run_planner_worker(text, run_id_guard, adapter, comp_mode, agents_snap, brain_model, ctx_snap, opt_hints=None)
                return

            # Step 2: Conditional Prompt Optimizer
            should_run, skip_reason = optimizer.should_run_optimizer(safe_orig, ctx_snap, mode=eff_opt_mode)
            opt_model_eff = model_config.resolve_optimizer_model(opt_model_pref)
            if not should_run:
                opt_res = optimizer._failure_state(safe_orig, eff_opt_mode, opt_model_eff, f"Optimizer skipped: {skip_reason}", status="skipped")
                with self._lock:
                    if self._state.get("run_id") != run_id_guard or self._global_cancel.is_set():
                        return
                    self._state["brain"]["optimizer"] = opt_res
                    self._persist()
                self._emit("optimizer.done", {"optimizer": opt_res, "run_id": run_id_guard, "original_prompt": safe_orig})
            else:
                orig_tok = optimizer.estimate_tokens(safe_orig)
                with self._lock:
                    if self._state.get("run_id") != run_id_guard or self._global_cancel.is_set():
                        return
                    self._state["brain"]["review_status"] = "Optimizing..."
                    self._state["brain"]["optimizer"].update({
                        "status": "running",
                        "model": opt_model_eff,
                        "engine": f"Optimizer (model {opt_model_eff})",
                        "original_tokens": orig_tok,
                    })
                    opt_t_lim = int((self._state.get("timeout_defaults") or {}).get("optimizer") or 30)
                    paid_ok = list(self._state.get("approved_paid_providers") or [])
                    self._persist()
                self._emit("optimizer.started", {"model": opt_model_eff, "mode": eff_opt_mode, "original_tokens": orig_tok, "run_id": run_id_guard, "original_prompt": safe_orig})
                self._emit_run_state()

                opt_res = _call_compat(
                    optimizer.optimize_prompt,
                    safe_orig,
                    self.cwd,
                    required={
                        "context_items": ctx_snap,
                        "mode": eff_opt_mode,
                        "model": opt_model_pref,
                        "cancel_event": self._global_cancel,
                    },
                    optional={"timeout_override": opt_t_lim, "approved_paid": paid_ok},
                )
                with self._lock:
                    if self._state.get("run_id") != run_id_guard:
                        return
                    cancelled_now = self._global_cancel.is_set()
                    if cancelled_now:
                        opt_res["status"] = "skipped"
                        opt_res["reason"] = "Stopped by user"
                        self._state["brain"]["optimizer"] = opt_res
                        self._persist()
                    else:
                        if opt_res.get("questions"):
                            opt_res["question_round_used"] = True
                            self._state["brain"]["optimizer"] = opt_res
                            self._state["brain"]["active_prompt"] = opt_res.get("effective_prompt") or safe_orig
                            self._state["brain"]["stage"] = "Clarify"
                            self._state["brain"]["review_status"] = "Clarifying questions ready"
                            self._state["run_state"] = "Clarifying"
                            self._persist()
                            paused = True
                        else:
                            paused = False
                            self._state["brain"]["optimizer"] = opt_res
                            self._state["brain"]["active_prompt"] = opt_res.get("effective_prompt") or safe_orig
                            self._state["brain"]["review_status"] = "Planning..."
                            self._persist()
                self._emit("optimizer.done", {"optimizer": opt_res, "run_id": run_id_guard, "original_prompt": safe_orig, "active_prompt": opt_res.get("effective_prompt") or safe_orig})
                if cancelled_now:
                    self._emit_run_state()
                    return
                if paused:
                    self._emit_run_state()
                    return
                self._emit_run_state()

            # Step 3: Run Brain planner on effective optimized prompt + criteria
            planner_input = optimizer.build_planner_prompt(opt_res)
            self._run_planner_worker(planner_input, run_id_guard, adapter, comp_mode, agents_snap, brain_model, ctx_snap, opt_hints=opt_res.get("hints"))

        resp = self.get_state()
        self._start_thread(target=_clarify_and_plan, name="clarify-and-plan")
        return resp

    def answer_optimizer_questions(
        self,
        answers: dict | None = None,
        proceed_with_assumptions: bool = False,
        tab_id: str | None = None,
    ) -> dict:
        """Apply user's one-round blocking question answers or assumptions and invoke planner once."""
        self.check_controller_tab(tab_id)
        with self._lock:
            if self._state.get("run_state") in ("Running", "Comparing"):
                raise ValueError("Cannot answer clarifying questions while workers are running")
            opt = self._state["brain"].get("optimizer") or {}
            if not isinstance(opt, dict):
                raise ValueError("No active optimizer state")
            orig = self._state["brain"].get("original_prompt") or self._state["brain"].get("active_prompt") or ""
            questions = list(opt.get("questions") or [])
            assumptions = list(opt.get("assumptions") or [])

            clar_lines: list[str] = []
            stored_answers: dict[str, str] = {}
            if proceed_with_assumptions:
                if assumptions:
                    clar_lines.extend(f"- Assumption: {redact.redact_secrets(str(a))}" for a in assumptions)
                else:
                    clar_lines.append("- Proceed with stated default assumptions.")
                opt["reason"] = "Proceeded with assumptions"
            else:
                ans_in = answers or {}
                for q_obj in questions:
                    q_txt = str(q_obj.get("q") or "").strip()
                    val = str(ans_in.get(q_txt) or "").strip()
                    if val:
                        safe_val = redact.redact_secrets(val[:220])
                        stored_answers[q_txt] = safe_val
                        clar_lines.append(f"- {q_txt} -> {safe_val}")
                if not clar_lines:
                    raise ValueError("Provide at least one answer or choose Proceed with assumptions")

            clar_txt = "\n".join(clar_lines)
            opt["questions"] = []
            opt["question_round_used"] = True
            opt["answers"] = stored_answers
            opt["clarifications_text"] = clar_txt
            planner_input = optimizer.build_planner_prompt(opt, clarifications=clar_txt)
            self._state["brain"]["active_prompt"] = planner_input or orig
            self._state["brain"]["review_status"] = "Planning..."
            self._state["run_state"] = "Planning"
            run_id_guard = self._state["run_id"]
            adapter, _ = self._active_adapter(allow_cached=True)
            comp_mode = self._state["comp_mode"]
            agents_snap = json.loads(json.dumps(self._state["agents"]))
            brain_model = self._state["brain"]["model"]
            ctx_snap = json.loads(json.dumps(self._state["brain"].get("context_files") or []))
            opt_hints = dict(opt.get("hints") or {})
            opt_snap = json.loads(json.dumps(opt))
            self._persist()

        self._add_message("user", f"Clarifications:\n{clar_txt}")
        self._emit("optimizer.done", {"optimizer": opt_snap})
        self._emit_run_state()
        resp = self.get_state()
        self._start_thread(
            target=self._run_planner_worker,
            args=(planner_input, run_id_guard, adapter, comp_mode, agents_snap, brain_model, ctx_snap, opt_hints),
            name="planner-worker",
        )
        return resp

    def replan_from_optimizer(
        self,
        use_original: bool = False,
        edited_prompt: str | None = None,
        tab_id: str | None = None,
    ) -> dict:
        """Re-plan using original prompt or edited optimized prompt without calling optimizer again."""
        self.check_controller_tab(tab_id)
        with self._lock:
            if self._state.get("run_state") in ("Running", "Comparing"):
                raise ValueError("Cannot re-plan after agents have started")
            if self._state["brain"].get("stage") in ("Dispatch", "Review", "Final"):
                raise ValueError("Cannot re-plan after agents have started")
            if any(a.get("status") not in ("idle", None) for a in self._state["agents"]):
                raise ValueError("Cannot re-plan after agents have started")
            opt = self._state["brain"].get("optimizer") or optimizer.empty_optimizer_state()
            orig = self._state["brain"].get("original_prompt") or self._state["brain"].get("active_prompt") or ""
            clar_txt = str(opt.get("clarifications_text") or "")

            if use_original:
                if not orig.strip():
                    raise ValueError("No original prompt available")
                opt["status"] = "skipped"
                opt["reason"] = "User selected original prompt"
                opt["questions"] = []
                opt["optimized_prompt"] = orig
                opt["effective_prompt"] = orig
                opt["optimized_tokens"] = optimizer.estimate_tokens(orig)
                opt["diff"] = ""
            elif edited_prompt is not None:
                clean_ed = redact.redact_secrets(str(edited_prompt).strip())
                if not clean_ed:
                    raise ValueError("Edited prompt cannot be empty")
                opt["optimized_prompt"] = clean_ed
                opt["effective_prompt"] = clean_ed
                opt["optimized_tokens"] = optimizer.estimate_tokens(clean_ed)
                opt["questions"] = []
                opt["diff"] = optimizer.compute_prompt_diff(orig, clean_ed)
                if opt.get("status") in ("skipped", "failed", "rejected", "passthrough"):
                    opt["status"] = "done"
                    opt["reason"] = "Edited manually"
            else:
                raise ValueError("Specify use_original=True or a new prompt")

            planner_input = optimizer.build_planner_prompt(opt, clarifications=clar_txt)
            self._state["brain"]["optimizer"] = opt
            self._state["brain"]["active_prompt"] = planner_input or orig
            self._state["brain"]["plan"] = None
            self._state["brain"]["stage"] = "Clarify"
            self._state["brain"]["review_status"] = "Planning..."
            self._state["run_state"] = "Planning"
            run_id_guard = self._state["run_id"]
            adapter, _ = self._active_adapter(allow_cached=True)
            comp_mode = self._state["comp_mode"]
            agents_snap = json.loads(json.dumps(self._state["agents"]))
            brain_model = self._state["brain"]["model"]
            ctx_snap = json.loads(json.dumps(self._state["brain"].get("context_files") or []))
            opt_hints = dict(opt.get("hints") or {})
            opt_snap = json.loads(json.dumps(opt))
            self._persist()

        self._emit("optimizer.done", {"optimizer": opt_snap, "run_id": run_id_guard, "original_prompt": orig, "active_prompt": planner_input or orig})
        self._emit_run_state()
        resp = self.get_state()
        self._start_thread(
            target=self._run_planner_worker,
            args=(planner_input, run_id_guard, adapter, comp_mode, agents_snap, brain_model, ctx_snap, opt_hints),
            name="planner-worker",
        )
        return resp

    def approve_plan(
        self,
        rows: list[dict] | None = None,
        auto_approve: bool | None = None,
        tab_id: str | None = None,
        confirm_paid: bool = False,
    ) -> dict:
        self.check_controller_tab(tab_id)
        with self._lock:
            if self._state.get("run_state") in ("Running", "Comparing") or any(
                a.get("status") in ("running", "retrying") for a in self._state["agents"]
            ):
                raise ApplyBlockedError("run_active", "A run is already active; stop it before starting another.")
            if auto_approve is not None:
                self._state["auto_approve"] = bool(auto_approve)
            if (tab_id or "").strip():
                self._state["controller_tab_id"] = str(tab_id).strip()
            plan = self._state["brain"].get("plan")
            if not plan or not plan.get("rows"):
                raise ValueError("No proposed plan to approve")
            use_rows = rows if rows else plan["rows"]
            cfg = runner.load_config()
            extra_allow = cfg.get("verify_allowlist")
            approved_cmds = list(self._state.get("approved_verify_cmds") or [])
            for r in use_rows:
                for single_cmd in safety.split_verify_lines(str(r.get("verify_cmd") or "")):
                    vchk = safety.check_verify_command(single_cmd, approved_cmds=approved_cmds, extra_allowlist=extra_allow)
                    if not vchk["ok"]:
                        raise ValueError(vchk["reason"])

            approved_paid = {str(p).strip().lower() for p in (self._state.get("approved_paid_providers") or []) if str(p).strip()}
            need_paid: list[dict] = []
            for r in use_rows:
                m_cand = str(r.get("model") or "").strip()
                if m_cand and m_cand != "Auto" and failover.is_paid_model(m_cand, cfg):
                    prov = failover.provider_of(m_cand)
                    if prov not in approved_paid:
                        need_paid.append({"target": r.get("agent_id") or r.get("title") or "agent", "model": m_cand, "provider": prov})
            b_mod = str(self._state["brain"].get("model") or "").strip()
            if b_mod and b_mod != "Auto" and failover.is_paid_model(b_mod, cfg):
                b_prov = failover.provider_of(b_mod)
                if b_prov not in approved_paid:
                    need_paid.append({"target": "brain", "model": b_mod, "provider": b_prov})
            if need_paid:
                if confirm_paid:
                    for item in need_paid:
                        if item["provider"] not in approved_paid:
                            approved_paid.add(item["provider"])
                    self._state["approved_paid_providers"] = sorted(approved_paid)
                else:
                    provs = sorted({x["provider"] for x in need_paid})
                    raise ApplyBlockedError(
                        "paid_provider",
                        f"Paid provider confirmation required for {', '.join(provs)}.",
                        {"providers": provs, "models": [x["model"] for x in need_paid]},
                    )

            plan["rows"] = use_rows
            plan["approved"] = True
            self._global_cancel.clear()
            self._cancel_events.clear()
            self._switch_events.clear()
            self._total_timeout_reason = ""
            self._agent_snapshots.clear()
            self._state["run_id"] = uuid.uuid4().hex[:8]
            self._state["run_started_at"] = time.time()
            self._state["run_retry_count"] = 0
            self._state["retry_counts"] = {}
            self._state["attempt_group"] = 1
            run_id = self._state["run_id"]

            assigned_ids = {r.get("agent_id") for r in use_rows if r.get("agent_id")}
            for a in self._state["agents"]:
                row = next((r for r in use_rows if r.get("agent_id") == a["id"]), None)
                if row:
                    a.update({
                        "assigned": True,
                        "role": str(row.get("role") or a["role"])[:24],
                        "tier": model_config.normalize_section_tier(row.get("tier")),
                        "model": str(row.get("model") or a["model"] or "Auto"),
                        "model_used": "",
                        "subtask": str(row.get("subtask") or ""),
                        "target_files": list(row.get("target_files") or a.get("target_files") or []),
                        "verify_cmd": str(row.get("verify_cmd") or ""),
                        "depends_on": list(row.get("depends_on") or []),
                        "status": "pending",
                        "task_id": uuid.uuid4().hex[:8],
                        "started_at": None,
                        "duration_sec": 0.0,
        "callback_errors": 0,
                        "logs": [],
                        "log_count": 0,
                        "files_changed": [],
                        "deleted_files": [],
                        "out_of_scope_files": [],
                        "diff": "",
                        "lines_added": 0,
                        "lines_deleted": 0,
                        "timeout_limit": 0,
                        "last_activity_ts": None,
                        "failure_kind": "",
                        "partial_work": {"count": 0, "files": [], "deleted": [], "diff_preview": "", "run_id": ""},
                        "attempt": 0,
                        "attempt_history": [],
                        "retry_wait_until": None,
                        "retry_next_model": "",
                        "suggestions": [],
                        "verify_exit_code": None,
                        "verify_error": "",
                        "retry_feedback": "",
                        "race_workdir": "",
                        "branch": "",
                        "commit": "",
                    })
                elif a["id"] not in assigned_ids:
                    a.update({"assigned": False, "status": "idle"})

            self._state["comp_result"] = None
            self._state["comp_report"] = None
            self._state["output"].update({"applied": False, "staged_files": [], "staged_unverified": False, "apply_files": [], "final_text": "", "verdict": "", "diff": "", "verify_log": ""})
            self._state["brain"]["stage"] = "Dispatch"
            self._state["brain"]["review_status"] = "Workers running..."
            self._state["brain"]["review_error"] = ""
            self._state["run_state"] = "Running"
            self._state["attention_pane"] = "agents"
            self._state["banner_error"] = None
            self._state["callback_errors"] = 0
            for a_rst in self._state["agents"]:
                a_rst["callback_errors"] = 0
            self._persist()
            ag_snaps = [_strip_transient_agent(a) for a in self._state["agents"]]
            target_ids = [r.get("agent_id") for r in use_rows if r.get("agent_id")]

        # Snapshot workspace dirty tree once per run (for both Split and Race)
        snap = sandbox.snapshot_dirty_tree(self.cwd, run_id)
        if snap:
            self._run_base_commit, self._run_repo_root = snap
            self._run_base_manifest = {}
            disk_snap = sandbox._scan_dir_files(self.cwd)
            hashes = {rel: hashlib.sha256(b).hexdigest() for rel, b in disk_snap.items()}
            with self._lock:
                self._state["run_base_commit"] = self._run_base_commit
                self._state["run_base_hashes"] = hashes
                self._persist()
        else:
            self._run_base_commit, self._run_repo_root = "", None
            self._run_base_manifest = sandbox._scan_dir_files(self.cwd)
            hashes = {rel: hashlib.sha256(b).hexdigest() for rel, b in self._run_base_manifest.items()}
            with self._lock:
                self._state["run_base_commit"] = ""
                self._state["run_base_hashes"] = hashes
                self._persist()

        for ag in ag_snaps:
            self._emit("agent.update", {"agent": ag})
        self._emit_run_state()

        resp = self.get_state()
        self._start_thread(target=self._execute_agents, args=(target_ids, False), name="execute-agents")
        return resp

    def _run_one_agent(
        self,
        agent_id: str,
        extra_feedback: str = "",
        timeout_override_sec: int | None = None,
        model_override: str | None = None,
        resume_partial: bool = False,
    ) -> dict:
        cfg = runner.load_config()
        rcfg = failover.get_retry_config(cfg)
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                return {"status": "stopped"}
            run_id = self._state["run_id"]
            comp_mode = self._state["comp_mode"]
            cancel_ev = threading.Event()
            switch_ev = threading.Event()
            self._cancel_events[agent_id] = cancel_ev
            self._switch_events[agent_id] = switch_ev

            chosen = (model_override or "").strip() or (a.get("model") or "Auto")
            idx = max(0, int(a.get("slot") or a.get("index") or 1) - 1)
            sec_tier = model_config.normalize_section_tier(a.get("tier"))
            approved_paid = list(self._state.get("approved_paid_providers") or [])

            avoid_provs: set[str] = set()
            race_excl: set[str] = set()
            for sib in self._state["agents"]:
                if sib["id"] == agent_id:
                    continue
                sib_m = (sib.get("model_used") or "").strip() or ("" if (sib.get("model") or "") in ("", "Auto") else (sib.get("model") or "").strip())
                if sib_m and sib.get("assigned"):
                    if sib.get("status") in ("pending", "running", "retrying"):
                        p = failover.provider_of(sib_m)
                        if p:
                            avoid_provs.add(p)
                    if comp_mode == "race":
                        race_excl.add(sib_m)

            base_spec = a.get("subtask") or ""
            if chosen == "Auto":
                eff_model = model_config.resolve_auto_model(
                    a.get("role", ""),
                    base_spec,
                    idx,
                    section_tier=sec_tier,
                    avoid_providers=avoid_provs,
                    exclude=(race_excl if comp_mode == "race" else None),
                    approved_paid=approved_paid,
                )
            else:
                eff_model = chosen
            a["model_used"] = eff_model

            target_files = list(a.get("target_files") or []) or None
            verify_cmd = a.get("verify_cmd") or ""
            tier_hint = sec_tier or ("reasoning" if "reason" in str(a.get("role", "")).lower() or "reason" in eff_model.lower() else "fast")
            t_defs = failover.resolve_timeouts(cfg, self._state.get("timeout_defaults"))
            hard_cap = int(timeout_override_sec or a.get("timeout_override") or t_defs.get(tier_hint, t_defs["fast"]))
            idle_cap = int(t_defs.get("idle_timeout_sec", 120))
            base_commit = self._run_base_commit
            repo_root = self._run_repo_root
            approved_cmds = list(self._state.get("approved_verify_cmds") or [])
            ctx_files = json.loads(json.dumps(self._state["brain"].get("context_files") or []))
            max_ctx_tok = int((self._state.get("limits") or {}).get("max_context_tokens") or fs_utils.get_context_token_budget())
            policy = str(self._state.get("resume_partial") or failover.resume_partial_policy(cfg))

        ctx_paths = [str(c.get("path") or "") for c in ctx_files if c.get("path")]
        ctx_block = ""
        if ctx_files:
            ctx_block, _ = fs_utils.read_context_snippets(self.cwd, ctx_files, redact_fn=redact.redact_secrets, budget_tokens=max_ctx_tok)

        local_attempt = 0
        timeout_retries_used = 0
        tried_models: set[str] = set()
        use_partial_this = bool(resume_partial)
        max_attempts = max(1, int(rcfg["max_attempts_per_agent"]))
        last_receipt: dict = {"status": "stopped"}

        try:
            while True:
                if cancel_ev.is_set() or self._global_cancel.is_set():
                    with self._lock:
                        a_ref = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                        if a_ref:
                            a_ref["status"] = "stopped"
                            a_ref["retry_wait_until"] = None
                            a_ref["retry_next_model"] = ""
                            self._persist()
                            ag_stop = _strip_transient_agent(a_ref)
                        else:
                            ag_stop = None
                    if ag_stop:
                        self._emit("agent.update", {"agent": ag_stop})
                    return {"status": "stopped"}

                local_attempt += 1
                with self._lock:
                    a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                    if not a:
                        return {"status": "stopped"}
                    task_id = a.get("task_id") if local_attempt == 1 and a.get("task_id") else uuid.uuid4().hex[:8]
                    prev_partial = dict(a.get("partial_work") or {})
                    # Refresh sibling models in Race mode so retries never steal another candidate's model
                    race_excl = set()
                    if comp_mode == "race":
                        for sib in self._state["agents"]:
                            if sib["id"] != agent_id and sib.get("assigned"):
                                sm = (sib.get("model_used") or "").strip() or (sib.get("model") or "").strip()
                                if sm and sm != "Auto":
                                    race_excl.add(sm)

                spec = base_spec
                if extra_feedback.strip():
                    spec = f"{spec}\n\nRetry feedback:\n{extra_feedback.strip()}"
                if ctx_paths:
                    spec = f"{spec}\n\nAttached context paths: {', '.join(ctx_paths)}"

                sb = sandbox.Sandbox.create(self.cwd, run_id, agent_id, base_commit=base_commit, repo_root=repo_root)
                if use_partial_this and prev_partial.get("count", 0) > 0:
                    applied = sandbox.apply_partial_work(self.cwd, sb.agent_cwd, prev_partial.get("run_id") or run_id, agent_id)
                    if applied.get("applied") or applied.get("deleted"):
                        spec = (
                            "NOTE: Your previous attempt was interrupted. Saved partial changes from that attempt have "
                            "already been applied to your workspace; review the applied changes first and finish/verify.\n\n"
                            + spec
                        )
                use_partial_this = (policy == "auto")

                attempt_started = time.time()
                with self._lock:
                    a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                    if not a:
                        sb.cleanup(delete_branch=True)
                        return {"status": "stopped"}
                    self._active_sandboxes[agent_id] = sb
                    cur_attempt_num = int(a.get("attempt") or 0) + 1
                    a.update({
                        "assigned": True,
                        "task_id": task_id,
                        "model_used": eff_model,
                        "status": "running",
                        "attempt": cur_attempt_num,
                        "started_at": attempt_started,
                        "last_activity_ts": attempt_started,
                        "timeout_limit": hard_cap,
                        "duration_sec": 0.0,
        "callback_errors": 0,
                        "logs": [],
                        "log_count": 0,
                        "verify_exit_code": None,
                        "verify_error": "",
                        "failure_kind": "",
                        "suggestions": [],
                        "retry_wait_until": None,
                        "retry_next_model": "",
                        "race_workdir": str(sb.agent_cwd) if comp_mode == "race" else "",
                        "branch": sb.branch,
                    })
                    self._persist()
                    ag_snap = _strip_transient_agent(a)
                self._emit("agent.update", {"agent": ag_snap})

                def on_chunk(chunk: str) -> None:
                    safe_chunk = redact.redact_secrets(chunk)
                    now_wall = time.time()
                    with self._lock:
                        agent_ref = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                        if not agent_ref:
                            return
                        lines = safe_chunk.splitlines() or [safe_chunk]
                        agent_ref["logs"].extend(lines)
                        agent_ref["log_count"] = int(agent_ref.get("log_count") or 0) + len(lines)
                        agent_ref["last_activity_ts"] = now_wall
                        if len(agent_ref["logs"]) > MAX_UI_LOG_LINES:
                            agent_ref["logs"] = agent_ref["logs"][-MAX_UI_LOG_LINES:]
                    self._emit("agent.log", {"agent_id": agent_id, "chunk": safe_chunk, "last_activity_ts": now_wall})

                def on_activity(ts: float) -> None:
                    with self._lock:
                        agent_ref = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                        if agent_ref:
                            agent_ref["last_activity_ts"] = ts

                merged_cancel = threading.Event()

                def _watch_cancel() -> None:
                    while not merged_cancel.is_set():
                        if self._global_cancel.is_set() or cancel_ev.is_set():
                            merged_cancel.set()
                            return
                        time.sleep(0.05)

                self._start_thread(target=_watch_cancel, name="watch-cancel")

                try:
                    wctx = safety.WorkerContext(
                        approved_verify_cmds=approved_cmds,
                        run_id=run_id,
                        agent_id=agent_id,
                        context_block=ctx_block,
                        context_paths=ctx_paths,
                    )
                    with wctx:
                        with failover.acquire_model_slot(eff_model, cfg=cfg, cancel_event=merged_cancel):
                            receipt = _call_compat(
                                runner.run_worker,
                                required={
                                    "task_spec": spec,
                                    "cwd": str(sb.agent_cwd),
                                    "tier": tier_hint,
                                    "target_files": target_files,
                                    "verify_cmd": verify_cmd,
                                    "task_id": task_id,
                                    "model_override": eff_model,
                                    "log_callback": on_chunk,
                                    "cancel_event": merged_cancel,
                                    "log_root": self.cwd,
                                },
                                optional={
                                    "timeout_sec": hard_cap,
                                    "idle_timeout_sec": idle_cap,
                                    "activity_callback": on_activity,
                                    "context": wctx,
                                },
                            )
                except Exception as exc:
                    err_msg = redact.redact_secrets(str(exc) or "Worker crashed")
                    receipt = {"status": "error", "duration_sec": 0.0, "model_used": eff_model, "verify_exit_code": -1, "verify_error_tail": err_msg}
                finally:
                    merged_cancel.set()

                last_receipt = receipt
                with self._lock:
                    still_exists = any(x["id"] == agent_id for x in self._state["agents"])
                if not still_exists:
                    with self._lock:
                        self._active_sandboxes.pop(agent_id, None)
                    sb.cleanup(delete_branch=True)
                    return {"status": "stopped"}

                cfg = runner.load_config()
                rcfg = failover.get_retry_config(cfg)
                partial_info = {"count": 0, "files": [], "deleted": [], "diff_preview": "", "run_id": run_id}
                sb_metrics: dict = {}
                try:
                    sb_metrics = sb.finalize(target_files=target_files, max_diff=int(cfg.get("max_diff_chars", 5000)))
                    if comp_mode == "race":
                        comp_engine.persist_race_outputs(
                            self.cwd,
                            run_id,
                            agent_id,
                            sb.agent_cwd,
                            sb_metrics.get("files_changed") or [],
                            sb_metrics.get("deleted_files") or [],
                        )
                    elif receipt.get("status") in ("timeout", "fail", "error") and (
                        sb_metrics.get("files_changed") or sb_metrics.get("deleted_files")
                    ):
                        pm = sandbox.persist_partial_work(
                            self.cwd,
                            run_id,
                            agent_id,
                            sb.agent_cwd,
                            sb_metrics.get("files_changed") or [],
                            sb_metrics.get("deleted_files") or [],
                            diff_preview=sb_metrics.get("diff_preview") or "",
                        )
                        partial_info = {
                            "run_id": run_id,
                            "count": int(pm.get("count", 0)),
                            "files": list(pm.get("files") or []),
                            "deleted": list(pm.get("deleted") or []),
                            "diff_preview": str(pm.get("diff_preview") or ""),
                        }
                finally:
                    with self._lock:
                        self._active_sandboxes.pop(agent_id, None)
                    sb.cleanup(delete_branch=(comp_mode == "race"))

                files_changed = sb_metrics.get("files_changed") or receipt.get("files_changed") or []
                oos_files = sb_metrics.get("out_of_scope_files") or receipt.get("out_of_scope_files") or []
                diff_prev = redact.redact_secrets(sb_metrics.get("diff_preview") or receipt.get("diff_preview") or "")
                added_ln = sb_metrics.get("lines_added") or 0
                removed_ln = sb_metrics.get("lines_deleted") or 0
                self._agent_snapshots[agent_id] = sb_metrics.get("snapshots") or {}

                was_cancelled = cancel_ev.is_set() or self._global_cancel.is_set() or receipt.get("status") == "stopped"
                r_st = "stopped" if was_cancelled else receipt.get("status", "fail")
                r_err = redact.redact_secrets(receipt.get("verify_error_tail") or "")
                used_m = receipt.get("model_used") or eff_model
                tried_models.add(used_m)
                cls_res = (
                    failover.classify_error(r_err, r_st, receipt.get("verify_exit_code"))
                    if r_st != "pass"
                    else {"kind": "", "infra": False, "retry_after_sec": None, "reason": ""}
                )
                if receipt.get("idle_timed_out"):
                    cls_res["kind"] = "idle_timeout"
                    cls_res["infra"] = True
                f_kind = cls_res.get("kind") or ""

                attempt_entry = {
                    "attempt": cur_attempt_num,
                    "task_id": task_id,
                    "model": used_m,
                    "status": r_st,
                    "failure_kind": f_kind,
                    "reason": redact.redact_secrets(cls_res.get("reason") or r_err)[:240],
                    "started": round(attempt_started, 3),
                    "ended": round(time.time(), 3),
                    "partial_files": list(partial_info.get("files") or []),
                }

                # Decide whether an automatic infrastructure retry applies
                should_retry = False
                next_model = used_m
                wait_sec = 0.0
                suggestions: list[str] = []

                if not was_cancelled and r_st != "pass" and cls_res.get("infra") and rcfg["auto"]:
                    with self._lock:
                        run_retries_now = int(self._state.get("run_retry_count") or 0)
                        max_run_retries = int(rcfg["max_retries_per_run"])
                    if local_attempt >= max_attempts or run_retries_now >= max_run_retries:
                        if f_kind in ("timeout", "idle_timeout"):
                            suggestions = ["Split this task", f"Raise timeout limit ({hard_cap}s)", "Switch to stronger model"]
                        else:
                            suggestions = ["Retry budget reached; switch model manually or adjust limits"]
                    elif f_kind in ("timeout", "idle_timeout"):
                        if timeout_retries_used >= int(rcfg["timeout"]["retries"]):
                            suggestions = ["Split this task", f"Raise timeout limit ({hard_cap}s)", "Switch to stronger model"]
                        else:
                            timeout_retries_used += 1
                            failover.mark_cooldown(used_m, f_kind, reason=cls_res.get("reason") or "")
                            nxt = None
                            if rcfg["timeout"]["switch_model"]:
                                nxt, _ = failover.next_healthy_model(
                                    tier_hint,
                                    current_model=used_m,
                                    exclude=tried_models | race_excl,
                                    prefer_different_provider=True,
                                    approved_paid=approved_paid,
                                    cfg=cfg,
                                )
                            next_model = nxt or used_m
                            hard_cap = min(3600, max(hard_cap + 1, int(round(hard_cap * float(rcfg["timeout"]["timeout_multiplier"])))))
                            should_retry = True
                    elif f_kind == "rate_limit":
                        failover.mark_cooldown(used_m, "rate_limit", cls_res.get("retry_after_sec"), reason=cls_res.get("reason") or "")
                        nxt = None
                        n_info: dict = {}
                        if rcfg["rate_limit"]["prefer_switch"]:
                            nxt, n_info = failover.next_healthy_model(
                                tier_hint,
                                current_model=used_m,
                                exclude=tried_models | race_excl,
                                prefer_different_provider=True,
                                approved_paid=approved_paid,
                                cfg=cfg,
                            )
                        if nxt:
                            next_model = nxt
                            should_retry = True
                        else:
                            max_w = int(rcfg["rate_limit"]["wait_if_no_alternative_max_sec"])
                            if max_w > 0:
                                ra = cls_res.get("retry_after_sec")
                                if ra is not None:
                                    wait_sec = float(min(max_w, max(1, ra)))
                                else:
                                    bk = rcfg["backoff"]
                                    wait_sec = min(float(bk["max_sec"]), max(0.5, float(bk["base_sec"]) * (2 ** (local_attempt - 1))))
                                next_model = used_m
                                should_retry = True
                            else:
                                paid_hint = " (confirm paid provider to use paid chain fallback)" if n_info.get("blocked_paid") else ""
                                suggestions = [f"Switch to a healthy model{paid_hint}"]
                    elif f_kind in ("auth", "model_not_found", "overloaded"):
                        failover.mark_cooldown(used_m, f_kind, cls_res.get("retry_after_sec"), reason=cls_res.get("reason") or "")
                        nxt, n_info = failover.next_healthy_model(
                            tier_hint,
                            current_model=used_m,
                            exclude=tried_models | race_excl,
                            prefer_different_provider=True,
                            approved_paid=approved_paid,
                            cfg=cfg,
                        )
                        if nxt:
                            next_model = nxt
                            should_retry = True
                        else:
                            paid_hint = " (confirm paid provider)" if n_info.get("blocked_paid") else ""
                            suggestions = [f"No healthy alternative model available{paid_hint}"]

                wait_until = (time.time() + wait_sec) if (should_retry and wait_sec > 0) else None
                retry_evt = None

                with self._lock:
                    a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                    if a:
                        cb_err_delta = int(receipt.get("callback_errors") or 0)
                        if cb_err_delta:
                            self._state["callback_errors"] = int(self._state.get("callback_errors") or 0) + cb_err_delta
                        hist = list(a.get("attempt_history") or [])
                        hist.append(attempt_entry)
                        a.update({
                            "status": "retrying" if should_retry else r_st,
                            "duration_sec": receipt.get("duration_sec", 0.0),
                            "callback_errors": int(a.get("callback_errors") or 0) + cb_err_delta,
                            "model_used": next_model if should_retry else used_m,
                            "files_changed": files_changed,
                            "deleted_files": sb_metrics.get("deleted_files") or [],
                            "out_of_scope_files": oos_files,
                            "diff": diff_prev,
                            "lines_added": added_ln,
                            "lines_deleted": removed_ln,
                            "branch": sb_metrics.get("branch") or "",
                            "commit": sb_metrics.get("commit") or "",
                            "verify_exit_code": receipt.get("verify_exit_code"),
                            "verify_error": r_err,
                            "failure_kind": f_kind,
                            "timeout_limit": receipt.get("timeout_limit") or hard_cap,
                            "partial_work": partial_info if r_st in ("timeout", "fail", "error") else {"count": 0, "files": [], "deleted": [], "diff_preview": "", "run_id": ""},
                            "attempt_history": hist[-20:],
                            "retry_wait_until": wait_until,
                            "retry_next_model": next_model if should_retry else "",
                            "suggestions": suggestions,
                        })
                        if should_retry:
                            self._state["run_retry_count"] = int(self._state.get("run_retry_count") or 0) + 1
                            switch_ev.clear()
                            retry_evt = {
                                "agent": agent_id,
                                "agent_id": agent_id,
                                "attempt": cur_attempt_num + 1,
                                "from": used_m,
                                "to": next_model,
                                "reason": attempt_entry["reason"] or f_kind,
                                "failure_kind": f_kind,
                                "wait_until": wait_until,
                            }
                        self._persist()
                        ag_snap = _strip_transient_agent(a)
                    else:
                        ag_snap = None
                if ag_snap:
                    self._emit("agent.update", {"agent": ag_snap})
                if retry_evt:
                    self._emit("agent.retry", retry_evt)

                if not should_retry:
                    return receipt

                if wait_sec > 0:
                    deadline = time.monotonic() + wait_sec
                    while time.monotonic() < deadline:
                        if cancel_ev.is_set() or self._global_cancel.is_set():
                            with self._lock:
                                a_ref = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                                if a_ref:
                                    a_ref["status"] = "stopped"
                                    a_ref["retry_wait_until"] = None
                                    a_ref["retry_next_model"] = ""
                                    self._persist()
                                    ag_stop = _strip_transient_agent(a_ref)
                                else:
                                    ag_stop = None
                            if ag_stop:
                                self._emit("agent.update", {"agent": ag_stop})
                            return {"status": "stopped"}
                        if switch_ev.is_set():
                            with self._lock:
                                a_ref = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                                ovr = (a_ref.get("retry_next_model") or "") if a_ref else ""
                                if ovr:
                                    next_model = ovr
                                else:
                                    alt_m, _ = failover.next_healthy_model(
                                        tier_hint,
                                        current_model=used_m,
                                        exclude=tried_models | race_excl,
                                        prefer_different_provider=True,
                                        approved_paid=approved_paid,
                                        cfg=cfg,
                                    )
                                    if alt_m:
                                        next_model = alt_m
                            break
                        time.sleep(0.05)

                eff_model = next_model
        finally:
            with self._lock:
                if self._cancel_events.get(agent_id) is cancel_ev:
                    self._cancel_events.pop(agent_id, None)
                if self._switch_events.get(agent_id) is switch_ev:
                    self._switch_events.pop(agent_id, None)
        return last_receipt

    def _execute_agents(
        self,
        agent_ids: list[str],
        single_retry: bool,
        timeout_override_sec: int | None = None,
        model_override: str | None = None,
        resume_partial: bool = False,
    ) -> None:
        if single_retry and agent_ids:
            with self._lock:
                a = next((x for x in self._state["agents"] if x["id"] == agent_ids[0]), None)
                fb = str((a or {}).get("retry_feedback") or "")
            self._run_one_agent(
                agent_ids[0],
                fb,
                timeout_override_sec=timeout_override_sec,
                model_override=model_override,
                resume_partial=resume_partial,
            )
        else:
            with self._lock:
                dag_nodes = []
                for aid in agent_ids:
                    ag = next((x for x in self._state["agents"] if x["id"] == aid), None)
                    if ag:
                        dag_nodes.append({"id": aid, "status": "pending", "depends_on": list(ag.get("depends_on") or [])})
                lim = dict(self._state.get("limits") or {})
                max_parallel = max(1, min(int(lim.get("max_parallel_agents", 3)), len(dag_nodes) or 1))
                max_total_sec = max(10, int(lim.get("max_total_run_sec", 1800)))
                run_id_guard = self._state.get("run_id")

            def _on_dag_update(node: dict) -> None:
                if node.get("status") == "blocked":
                    err_txt = (node.get("result") or {}).get("error") or "Blocked because an upstream agent did not pass."
                    with self._lock:
                        ag = next((x for x in self._state["agents"] if x["id"] == node["id"]), None)
                        if ag:
                            ag["status"] = "blocked"
                            ag["verify_error"] = err_txt
                            self._persist()
                            ag_snap = _strip_transient_agent(ag)
                        else:
                            ag_snap = None
                    if ag_snap:
                        self._emit("agent.update", {"agent": ag_snap})

            def _on_total_timeout() -> None:
                with self._lock:
                    if self._state.get("run_id") != run_id_guard:
                        return
                    self._total_timeout_reason = f"Run exceeded max_total_run_sec ({max_total_sec}s) and was stopped."
                self._global_cancel.set()

            watchdog = threading.Timer(float(max_total_sec), _on_total_timeout)
            watchdog.daemon = True
            watchdog.start()
            try:
                plan_engine.execute_dag(
                    nodes=dag_nodes,
                    max_parallel=max_parallel,
                    run_fn=lambda n: self._run_one_agent(n["id"]),
                    cancel_event=self._global_cancel,
                    on_update=_on_dag_update,
                    on_error=lambda exc: self._emit("error", {"message": brain_adapter.redact_secrets(str(exc))}),
                )
            finally:
                watchdog.cancel()

        self._finish_pipeline()

    def _finish_pipeline(self) -> None:
        with self._pipeline_lock:
            self._finish_pipeline_locked()

    def _finish_pipeline_locked(self) -> None:
        with self._lock:
            if self._global_cancel.is_set():
                run_id = self._state["run_id"]
                t_reason = self._total_timeout_reason
                self._state["controller_tab_id"] = ""
                if t_reason:
                    self._state["run_state"] = "Error"
                    self._state["brain"]["review_status"] = t_reason
                    self._state["banner_error"] = {"agent_id": "", "agent_name": "Run timeout", "reason": t_reason}
                    self._state["attention_pane"] = "brain"
                else:
                    self._state["run_state"] = "Idle"
                    self._state["brain"]["review_status"] = "Stopped"
                    self._state["attention_pane"] = ""
                self._persist()
                cancelled = True
                timeout_msg = t_reason
            else:
                timeout_msg = ""
                cancelled = False
                self._state["run_state"] = "Comparing"
                self._state["brain"]["stage"] = "Review"
                self._state["brain"]["review_status"] = "Sending verdict to Brain..."
                self._state["brain"]["review_error"] = ""
                self._state["output"]["active_tab"] = "verdict"
                self._state["attention_pane"] = "output"
                self._persist()
                mode = self._state["comp_mode"]
                run_id = self._state["run_id"]
                prompt = self._state["brain"].get("active_prompt") or ""
                acc_criteria = list((self._state["brain"].get("optimizer") or {}).get("validation") or [])[:8]
                approved_cmds = list(self._state.get("approved_verify_cmds") or [])
                agents_snap = [
                    dict(json.loads(json.dumps(a)), snapshots=self._agent_snapshots.get(a["id"], {}))
                    for a in self._state["agents"]
                ]

        if cancelled:
            sandbox.cleanup_run(self.cwd, run_id)
            if timeout_msg:
                self._add_message("system", timeout_msg, kind="banner")
            self._emit_run_state()
            return

        self._emit_run_state()

        if self._closed or not self.cwd.is_dir():
            if not self.cwd.is_dir():
                sandbox.cleanup_run(self.cwd, run_id)
            with self._lock:
                self._state["controller_tab_id"] = ""
                if not self._closed:
                    self._state["run_state"] = "Idle"
                    self._state["brain"]["review_status"] = "Workspace directory no longer exists."
            self._emit_run_state()
            return

        try:
            if mode == "race":
                comp = comp_engine.compare_race(str(self.cwd), agents_snap, run_id=run_id)
                sandbox.cleanup_run(self.cwd, run_id)
            else:
                comp = comp_engine.integrate_split(
                    str(self.cwd),
                    run_id,
                    agents_snap,
                    base_commit=self._run_base_commit,
                    repo_root=self._run_repo_root,
                    base_manifest=self._run_base_manifest,
                    approved_verify_cmds=approved_cmds,
                )
        except OSError as exc:
            if self._closed or not self.cwd.is_dir():
                _LOG.warning(
                    "Finish pipeline aborted after workspace error on %s: %s",
                    redact.redact_secrets(str(self.cwd)),
                    redact.redact_secrets(str(exc)),
                )
                with self._lock:
                    self._state["controller_tab_id"] = ""
                    self._state["run_state"] = "Idle" if self._closed else "Error"
                    self._state["brain"]["review_status"] = "Workspace directory unavailable during finish."
                self._emit_run_state()
                return
            raise

        with self._lock:
            base_hashes = dict(self._state.get("run_base_hashes") or {})
        tampered_files: list[str] = []
        if base_hashes and self.cwd.is_dir():
            cur_disk = sandbox._scan_dir_files(self.cwd)
            cur_hashes = {rel: hashlib.sha256(b).hexdigest() for rel, b in cur_disk.items()}
            for rel in sorted(set(base_hashes.keys()) | set(cur_hashes.keys())):
                if base_hashes.get(rel) != cur_hashes.get(rel):
                    tampered_files.append(redact.redact_secrets(rel))
        if tampered_files:
            t_list = tampered_files[:50]
            comp["tamper_detected"] = True
            comp["tampered_files"] = t_list
            comp["tamper_warning"] = "Needs attention: worker modified the real workspace"
            comp["overall"] = safety.CompOverall.NEEDS_ATTENTION
            comp["summary"] = redact.redact_secrets(
                f"Needs attention: worker modified the real workspace ({len(t_list)} file(s): {', '.join(t_list[:5])}{'...' if len(t_list) > 5 else ''})"
            )

        comp_report = comp_engine.build_comp_report(comp, agents_snap, prompt, acceptance_criteria=acc_criteria)
        if tampered_files:
            t_list = list(comp.get("tampered_files") or [])
            comp_report["tamper_detected"] = True
            comp_report["tamper_warning"] = comp["tamper_warning"]
            comp_report["tampered_files"] = t_list
            risks = list(comp_report.get("risks") or [])
            risks.insert(0, redact.redact_secrets(f"Needs attention: worker modified the real workspace: {', '.join(t_list[:10])}"))
            comp_report["risks"] = risks[:12]

        with self._lock:
            row_map = {r["agent_id"]: r for r in (comp.get("rows") or comp.get("candidates") or [])}
            updated_agents: list[dict] = []
            for a in self._state["agents"]:
                if a["id"] in row_map and row_map[a["id"]].get("retry_feedback"):
                    a["retry_feedback"] = row_map[a["id"]]["retry_feedback"]
                    updated_agents.append(_strip_transient_agent(a))
            self._state["comp_result"] = comp
            self._state["comp_report"] = comp_report
            self._state["output"]["verdict"] = comp["summary"]
            self._state["output"]["diff"] = comp.get("diff") or ""
            self._state["output"]["verify_log"] = comp.get("verify_log") or ""
            staged = comp.get("staged_files") or []
            staged_unverified = bool(comp.get("staged_unverified", False))
            self._state["output"]["staged_unverified"] = staged_unverified
            self._state["output"]["staged_files"] = [
                {"path": s["path"], "size": s.get("size", 0), "deleted": s.get("deleted", False), "verified": bool(s.get("verified", not staged_unverified))}
                for s in staged
            ]
            self._state["output"]["apply_files"] = [s["path"] for s in staged]
            self._state["output"]["applied"] = False
            self._state["brain"]["review_status"] = "Brain reviewing..."
            attempt_grp = int(self._state.get("attempt_group") or 1)
            self._persist()
            comp_snap = json.loads(json.dumps(comp))
            rep_snap = json.loads(json.dumps(comp_report))

        for ag in updated_agents:
            self._emit("agent.update", {"agent": ag})
        # Step 2: Emit comp.result
        self._emit("comp.result", {"comp_result": comp_snap, "comp_report": rep_snap, "output_tab": "verdict"})
        # Step 3: Post kind=comp_report message into Brain thread (collapsed by default in UI)
        self._add_message(
            "brain",
            comp["summary"],
            kind="comp_report",
            extra={"comp_report": rep_snap, "attempt_group": attempt_grp},
            dedupe_group=attempt_grp,
        )
        self._emit_run_state()

        # Steps 4-7: Call BrainAdapter.review(comp_report), update stepper, store output, handle auto-retry
        self._run_brain_review_sequence()

    def _run_brain_review_sequence(self) -> None:
        with self._lock:
            comp = json.loads(json.dumps(self._state.get("comp_result") or {}))
            comp_report = json.loads(json.dumps(self._state.get("comp_report") or {}))
            prompt = self._state["brain"].get("active_prompt") or ""
            brain_model = self._state["brain"]["model"]
            ctx_snap = json.loads(json.dumps(self._state["brain"].get("context_files") or []))
            agents_snap = json.loads(json.dumps(self._state["agents"]))
            adapter, _ = self._active_adapter(allow_cached=True)
            t_defs = dict(self._state.get("timeout_defaults") or failover.resolve_timeouts())
            paid_ok = list(self._state.get("approved_paid_providers") or [])
            attempt_grp = int(self._state.get("attempt_group") or 1)
            self._state["brain"]["stage"] = "Review"
            self._state["brain"]["review_status"] = "Brain reviewing..."
            self._state["brain"]["review_error"] = ""
            self._persist()
        self._emit_run_state()

        review_res = _call_compat(
            adapter.review,
            comp_report,
            prompt,
            agents_snap,
            brain_model,
            required={"cwd": str(self.cwd), "context_items": ctx_snap},
            optional={"timeout_override": t_defs.get("brain"), "approved_paid": paid_ok},
        )

        review_engine = str(review_res.get("engine") or f"Brain (model {brain_model or 'unknown'})")
        auto_retry_target: tuple[str, str, str] | None = None
        if not review_res.get("ok"):
            err = review_res.get("error") or "Brain review failed"
            self._add_message(
                "system",
                f"Brain review failed: {err}. Use Resend to retry review.",
                kind="banner",
                extra={"attempt_group": attempt_grp},
                engine=review_engine,
            )
            with self._lock:
                self._active_adapter(allow_cached=True)
                self._state["brain"]["review_status"] = f"Review failed: {err}"
                self._state["brain"]["review_error"] = err
                self._state["run_state"] = "Error"
                self._state["controller_tab_id"] = ""
                self._state["attention_pane"] = "brain"
                self._persist()
            self._emit_run_state()
            return

        if ign := review_res.get("ignored_retry"):
            self._add_message(
                "system",
                f"Ignored unknown RETRY_AGENT '{ign.get('agent_id')}' ({ign.get('reason')}).",
                kind="info",
                extra={"attempt_group": attempt_grp},
                engine=review_engine,
            )
        reaction_txt = review_res.get("reaction") or comp.get("summary") or "Final review ready."
        self._add_message(
            "brain",
            reaction_txt,
            kind="review",
            extra={"attempt_group": attempt_grp},
            engine=review_engine,
            dedupe_group=attempt_grp,
        )

        with self._lock:
            self._active_adapter(allow_cached=True)
            overall = comp.get("overall", "FAIL")
            self._state["brain"]["stage"] = "Final"
            self._state["brain"]["review_status"] = "Final ready"
            self._state["brain"]["review_error"] = ""
            self._state["output"]["final_text"] = review_res.get("final_text") or comp.get("summary") or ""
            self._state["output"]["active_tab"] = "final"

            valid_ids = {a["id"] for a in self._state["agents"]}
            retry_aid = review_res.get("retry_agent_id")
            if retry_aid and retry_aid not in valid_ids:
                retry_aid = None
            retry_reason = review_res.get("retry_reason") or ""
            retry_tier = str(review_res.get("retry_tier") or "")
            overall = safety.normalize_comp_overall(comp.get("overall"), default=safety.CompOverall.FAIL)
            if overall == safety.CompOverall.PASS:
                self._state["run_state"] = safety.RunState.DONE
                self._state["controller_tab_id"] = ""
                self._state["banner_error"] = None
                self._state["attention_pane"] = "output"
            else:
                failing = comp.get("failing_agents") or []
                first = failing[0] if failing else {}
                target_id = retry_aid or (first.get("agent_id") if not review_res.get("ignored_retry") else "") or ""
                target_ag = next((a for a in self._state["agents"] if a["id"] == target_id), None)
                target_name = (target_ag or {}).get("name") or first.get("name") or "Agent"
                reason_txt = retry_reason or first.get("reason") or comp.get("summary") or "Needs attention"
                self._state["run_state"] = safety.RunState.NEEDS_ATTENTION if overall == safety.CompOverall.NEEDS_ATTENTION else safety.RunState.ERROR
                self._state["controller_tab_id"] = ""
                self._state["banner_error"] = {
                    "agent_id": target_id,
                    "agent_name": target_name,
                    "reason": reason_txt,
                    "tier": retry_tier,
                    "tampered_files": list(comp.get("tampered_files") or []),
                }
                if comp.get("tamper_detected"):
                    t_files = list(comp.get("tampered_files") or [])
                    t_reason = redact.redact_secrets(
                        f"Needs attention: worker modified the real workspace ({', '.join(t_files[:8])}{'...' if len(t_files) > 8 else ''})"
                    )
                    self._state["run_state"] = safety.RunState.NEEDS_ATTENTION
                    self._state["brain"]["review_status"] = "Needs attention: worker modified the real workspace"
                    self._state["banner_error"] = {
                        "agent_id": target_id,
                        "agent_name": "Workspace guard",
                        "reason": t_reason,
                        "tier": retry_tier,
                        "tampered_files": t_files,
                    }
                self._state["attention_pane"] = target_id or "output"
                if self._state.get("auto_retry") and target_id and target_ag:
                    cnt = int(self._state.get("retry_counts", {}).get(target_id, 0))
                    max_r = int(self._state.get("max_retries", 2))
                    if cnt < max_r:
                        auto_retry_target = (target_id, reason_txt, retry_tier)

            self._persist()
            out_snap = json.loads(json.dumps(self._state["output"]))
            run_state_snap = self._state["run_state"]
            banner_snap = json.loads(json.dumps(self._state["banner_error"]))

        self._emit("output.ready", {"output": out_snap, "run_state": run_state_snap, "brain_stage": "Final", "banner_error": banner_snap})
        self._emit_run_state()

        if auto_retry_target:
            aid, rsn, r_tier = auto_retry_target
            self.retry_agent(aid, f"Auto-retry: {rsn}", tier_hint=r_tier)

    def resend_brain_review(self) -> dict:
        with self._lock:
            if not self._state.get("comp_report"):
                raise ValueError("No comp_report available to resend")
        resp = self.get_state()
        self._start_thread(target=self._run_brain_review_sequence, name="brain-review")
        return resp

    def resolve_conflict(self, path_str: str, choice: str, manual_content: str | None = None) -> dict:
        with self._lock:
            comp = self._state.get("comp_result")
            if not comp or not (comp.get("conflicts") or []):
                raise ValueError("No merge conflicts to resolve")
            conflict = next((c for c in comp["conflicts"] if c.get("path") == path_str), None)
            if not conflict:
                raise ValueError(f"Conflict not found for {path_str}")
            prompt = self._state["brain"].get("active_prompt") or ""
            brain_model = self._state["brain"]["model"]
            adapter, _ = self._active_adapter(allow_cached=True)
            t_defs = dict(self._state.get("timeout_defaults") or failover.resolve_timeouts())
            paid_ok = list(self._state.get("approved_paid_providers") or [])
            run_id = self._state["run_id"]
            agents_snap = json.loads(json.dumps(self._state["agents"]))

        if choice == "keep_a":
            resolved_txt = conflict.get("version_a") or ""
        elif choice == "keep_b":
            resolved_txt = conflict.get("version_b") or ""
        elif choice == "brain":
            resolved_txt = _call_compat(
                adapter.resolve_conflict,
                conflict,
                prompt,
                brain_model,
                required={"cwd": str(self.cwd)},
                optional={"timeout_override": t_defs.get("brain"), "approved_paid": paid_ok},
            )
        elif choice == "manual":
            if manual_content is None:
                raise ValueError("Manual conflict resolution requires content")
            resolved_txt = str(manual_content)
        else:
            raise ValueError(f"Invalid conflict resolution choice: {choice}")

        updated_comp = comp_engine.resolve_and_reverify_split(
            str(self.cwd),
            run_id,
            comp,
            agents_snap,
            path_str,
            choice,
            resolved_txt,
            base_commit=self._run_base_commit,
            repo_root=self._run_repo_root,
            approved_verify_cmds=self._state.get("approved_verify_cmds") or [],
        )
        comp_report = comp_engine.build_comp_report(updated_comp, agents_snap, prompt)

        with self._lock:
            self._state["comp_result"] = updated_comp
            self._state["comp_report"] = comp_report
            self._state["output"]["verdict"] = updated_comp["summary"]
            self._state["output"]["diff"] = updated_comp.get("diff") or ""
            self._state["output"]["verify_log"] = updated_comp.get("verify_log") or ""
            staged = updated_comp.get("staged_files") or []
            staged_unverified = bool(updated_comp.get("staged_unverified", False))
            self._state["output"]["staged_unverified"] = staged_unverified
            self._state["output"]["staged_files"] = [
                {"path": s["path"], "size": s.get("size", 0), "deleted": s.get("deleted", False), "verified": bool(s.get("verified", not staged_unverified))}
                for s in staged
            ]
            self._state["output"]["apply_files"] = [s["path"] for s in staged]
            self._state["output"]["applied"] = False
            unresolved = [c for c in (updated_comp.get("conflicts") or []) if c.get("resolution") is None]
            self._persist()
            comp_snap = json.loads(json.dumps(updated_comp))
            rep_snap = json.loads(json.dumps(comp_report))

        self._emit("comp.result", {"comp_result": comp_snap, "comp_report": rep_snap, "output_tab": "verdict"})
        if not unresolved:
            self._run_brain_review_sequence()
        return self.get_state()

    def retry_agent(
        self,
        agent_id: str,
        feedback: str = "",
        tab_id: str | None = None,
        resume_partial: bool | None = None,
        timeout_sec: int | None = None,
        model_override: str | None = None,
        tier_hint: str = "",
    ) -> dict:
        self.check_controller_tab(tab_id)
        t_ovr = failover.validate_timeout_override(timeout_sec) if timeout_sec is not None else None
        cfg = runner.load_config()
        rcfg = failover.get_retry_config(cfg)
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                raise ValueError(f"Unknown agent {agent_id}")
            if a.get("status") == "running":
                raise ApplyBlockedError("agent_running", f"{a['name']} is already running.")
            if a.get("status") == "retrying":
                if model_override and model_override.strip():
                    clean_ov = model_override.strip()
                    approved_paid = {str(p).strip().lower() for p in (self._state.get("approved_paid_providers") or []) if str(p).strip()}
                    if failover.is_paid_model(clean_ov, cfg) and failover.provider_of(clean_ov) not in approved_paid:
                        prov = failover.provider_of(clean_ov)
                        raise ApplyBlockedError("paid_provider", f"Paid provider confirmation required for {prov}.", {"providers": [prov], "models": [clean_ov]})
                    a["model"] = clean_ov
                    a["retry_next_model"] = clean_ov
                if sw := self._switch_events.get(agent_id):
                    sw.set()
                self._persist()
                return self.get_state()
            if not (a.get("subtask") or "").strip():
                raise ValueError(f"{a['name']} has no subtask yet")
            if model_override and model_override.strip():
                clean_ov = model_override.strip()
                approved_paid = {str(p).strip().lower() for p in (self._state.get("approved_paid_providers") or []) if str(p).strip()}
                if failover.is_paid_model(clean_ov, cfg) and failover.provider_of(clean_ov) not in approved_paid:
                    prov = failover.provider_of(clean_ov)
                    raise ApplyBlockedError("paid_provider", f"Paid provider confirmation required for {prov}.", {"providers": [prov], "models": [clean_ov]})
            cnt = int(self._state.get("retry_counts", {}).get(agent_id, 0))
            max_r = int(self._state.get("max_retries", 2))
            if cnt >= max_r:
                raise ValueError(f"Max retries ({max_r}) reached for {a['name']}")
            run_r = int(self._state.get("run_retry_count") or 0)
            max_run_r = int(rcfg["max_retries_per_run"])
            if run_r >= max_run_r:
                raise ValueError(f"Max retries per run ({max_run_r}) reached")
            self._state["retry_counts"][agent_id] = cnt + 1
            self._state["run_retry_count"] = run_r + 1
            self._state["attempt_group"] = int(self._state.get("attempt_group") or 1) + 1
            if (tab_id or "").strip():
                self._state["controller_tab_id"] = str(tab_id).strip()
            fb = feedback.strip() or str(a.get("retry_feedback") or "")
            policy = str(self._state.get("resume_partial") or failover.resume_partial_policy())
            has_partial = int((a.get("partial_work") or {}).get("count") or 0) > 0
            if policy == "never":
                use_partial = False
            elif resume_partial is not None:
                use_partial = bool(resume_partial) and has_partial
            else:
                use_partial = (policy == "auto") and has_partial
            if model_override and model_override.strip():
                a["model"] = model_override.strip()
            elif (tier_hint or "").strip().lower() in ("fast", "reasoning"):
                clean_th = tier_hint.strip().lower()
                a["tier"] = clean_th
                a["model"] = "Auto"
            a["retry_feedback"] = fb
            a["task_id"] = uuid.uuid4().hex[:8]
            a["status"] = "pending"
            self._global_cancel.clear()
            self._total_timeout_reason = ""
            self._state["run_state"] = "Running"
            if not self._state.get("run_started_at"):
                self._state["run_started_at"] = time.time()
            self._state["brain"]["stage"] = "Dispatch"
            self._state["brain"]["review_status"] = "Retrying worker..."
            self._state["banner_error"] = None
            self._state["attention_pane"] = agent_id
            if not self._run_base_commit:
                snap = sandbox.snapshot_dirty_tree(self.cwd, self._state["run_id"])
                if snap:
                    self._run_base_commit, self._run_repo_root = snap
            self._persist()
            ag_snap = _strip_transient_agent(a)

        self._emit("agent.update", {"agent": ag_snap})
        self._emit_run_state()
        resp = self.get_state()
        self._start_thread(
            target=self._execute_agents,
            args=([agent_id], True, t_ovr, model_override, use_partial),
            name="retry-agent",
        )
        return resp

    def stop(self, agent_id: str | None = None) -> dict:
        sandboxes_to_clean: list[sandbox.Sandbox] = []
        run_id_to_clean = ""
        with self._lock:
            if agent_id:
                if ev := self._cancel_events.get(agent_id):
                    ev.set()
                if sw := self._switch_events.get(agent_id):
                    sw.set()
                ag = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                if ag and ag.get("status") in ("retrying", "pending"):
                    ag["status"] = "stopped"
                    ag["retry_wait_until"] = None
                    ag["retry_next_model"] = ""
                if sb := self._active_sandboxes.pop(agent_id, None):
                    sandboxes_to_clean.append(sb)
            else:
                self._global_cancel.set()
                self._state["controller_tab_id"] = ""
                for ev in self._cancel_events.values():
                    ev.set()
                for sw in self._switch_events.values():
                    sw.set()
                for ag in self._state["agents"]:
                    if ag.get("status") in ("retrying", "pending"):
                        ag["status"] = "stopped"
                        ag["retry_wait_until"] = None
                        ag["retry_next_model"] = ""
                sandboxes_to_clean = list(self._active_sandboxes.values())
                self._active_sandboxes.clear()
                run_id_to_clean = self._state["run_id"]
                if self._state["run_state"] in ("Clarifying", "Planning", "Running", "Comparing"):
                    self._state["run_state"] = "Idle"
                    self._state["brain"]["review_status"] = "Stopped"
                    self._state["attention_pane"] = ""
                    opt = self._state["brain"].get("optimizer")
                    if isinstance(opt, dict):
                        if opt.get("status") == "running":
                            opt["status"] = "skipped"
                            opt["reason"] = "Stopped by user"
                        opt["questions"] = []
            self._persist()

        if sandboxes_to_clean:
            time.sleep(0.15)
            for sb in sandboxes_to_clean:
                sb.cleanup(delete_branch=True)
        if run_id_to_clean:
            sandbox.cleanup_run(self.cwd, run_id_to_clean)
        self._emit_run_state()
        return self.get_state()

    def _resolve_staged_locked(self) -> list[dict]:
        comp = self._state.get("comp_result") or {}
        if comp.get("staged_error"):
            raise ValueError(str(comp["staged_error"]))
        staged = comp.get("staged_files") or []
        if self._state["comp_mode"] == "race":
            winner_id = comp.get("winner_id")
            if winner_id:
                persisted, p_err = comp_engine.load_race_staged(self.cwd, self._state.get("run_id") or "", winner_id)
                if p_err:
                    raise ValueError(p_err)
                if persisted:
                    return persisted
            cand = next((c for c in comp.get("candidates") or [] if c["agent_id"] == winner_id), None)
            if not cand:
                raise ValueError("No winning Race candidate selected")
            if not staged and cand.get("race_workdir") and Path(cand["race_workdir"]).is_dir():
                staged = comp_engine.collect_staged_files(Path(cand["race_workdir"]), cand.get("files") or [])
        return staged

    def get_apply_preview(self) -> dict:
        with self._lock:
            comp = self._state.get("comp_result") or {}
            staged = self._resolve_staged_locked() if comp else []
            overall = comp.get("overall") or "Idle"
            verify_failed = bool(comp) and (overall != "PASS" or (comp.get("mode") == "split" and comp.get("integrated_verify_passed") is False))
            base_c = self._run_base_commit or self._state.get("run_base_commit") or ""
            repo_r = self._run_repo_root or (sandbox.git_repo_root(self.cwd) if base_c else None)
            b_manifest = snapshot(self._run_base_manifest) if (not base_c and self._run_base_manifest) else None
            b_hashes = self._state.get("run_base_hashes") or None
            dirty = comp_engine.detect_apply_conflicts(
                self.cwd,
                staged,
                base_commit=base_c,
                repo_root=repo_r,
                base_manifest=b_manifest,
                base_hashes=b_hashes,
            ) if staged else []
            return {
                "overall": overall,
                "verify_failed": verify_failed,
                "modified_files": dirty,
                "apply_files": [s.get("path") for s in staged if s.get("path")],
                "run_id": self._state.get("run_id") or "",
            }

    def apply_output(
        self,
        confirmed: bool,
        force_failed: bool = False,
        overwrite_files: list[str] | None = None,
    ) -> dict:
        if not confirmed:
            raise ValueError("Confirmation required before applying changes to workspace")
        with self._lock:
            comp = self._state.get("comp_result") or {}
            unresolved = [c for c in (comp.get("conflicts") or []) if c.get("resolution") is None]
            if unresolved:
                raise ValueError("Resolve all merge conflicts before applying changes")
            staged = self._resolve_staged_locked()
            if not staged:
                raise ValueError("No verified integrated changes available to apply")

            overall = comp.get("overall") or "FAIL"
            verify_failed = (overall != "PASS") or (comp.get("mode") == "split" and comp.get("integrated_verify_passed") is False)
            base_c = self._run_base_commit or self._state.get("run_base_commit") or ""
            repo_r = self._run_repo_root or (sandbox.git_repo_root(self.cwd) if base_c else None)
            b_manifest = snapshot(self._run_base_manifest) if (not base_c and self._run_base_manifest) else None
            b_hashes = self._state.get("run_base_hashes") or None
            dirty = comp_engine.detect_apply_conflicts(
                self.cwd,
                staged,
                base_commit=base_c,
                repo_root=repo_r,
                base_manifest=b_manifest,
                base_hashes=b_hashes,
            )

            if verify_failed and not force_failed:
                raise ApplyBlockedError(
                    "verify_failed",
                    f"Cannot apply while status is {overall}; tick 'Apply anyway (verification failed)' to override.",
                    {"verify_failed": True, "overall": overall, "modified_files": dirty},
                )

            overwrite_set = {Path(str(p)).as_posix().lstrip("/") for p in (overwrite_files or [])}
            unacked = [d for d in dirty if d["path"] not in overwrite_set]
            if unacked:
                names = ", ".join(d["path"] for d in unacked[:4])
                raise ApplyBlockedError(
                    "dirty_targets",
                    f"Working tree file(s) changed since snapshot ({names}); confirm per-file Overwrite.",
                    {"verify_failed": verify_failed, "overall": overall, "modified_files": unacked},
                )

            run_id = self._state.get("run_id") or uuid.uuid4().hex[:8]
            bak_dir = self.cwd / ".orch" / "backup" / run_id
            applied = comp_engine.apply_files(
                self.cwd,
                staged,
                backup_dir=bak_dir,
                overwrite_files=overwrite_set,
                base_commit=base_c,
                repo_root=repo_r,
                base_manifest=b_manifest,
                base_hashes=b_hashes,
            )
            bak_rel = f".orch/backup/{run_id}" if bak_dir.is_dir() else ""
            applied_runs = list(self._state.get("applied_runs") or [])
            if run_id and run_id not in applied_runs:
                applied_runs.append(run_id)
            self._state["applied_runs"] = applied_runs[-50:]
            self._state["output"]["applied"] = True
            self._state["output"]["backup_dir"] = bak_rel
            self._persist()
            out_snap = json.loads(json.dumps(self._state["output"]))
            run_state_snap = self._state["run_state"]
            stage_snap = self._state["brain"]["stage"]

        bak_note = f" (backup saved in {bak_rel})" if bak_rel else ""
        self._add_message("system", f"Applied changes to workspace ({len(applied)} file(s): {', '.join(applied[:6]) or 'done'}){bak_note}.")
        self._emit("output.ready", {"output": out_snap, "run_state": run_state_snap, "brain_stage": stage_snap})
        return {"applied": applied, "backup_dir": bak_rel, "output": out_snap}

    def save_output_file(self) -> dict:
        with self._lock:
            text = redact.redact_secrets(self._state["output"].get("final_text") or self._state["output"].get("verdict") or "No output yet.")
            out_dir = self.cwd / ".agent-orch" / "outputs"
            out_dir.mkdir(parents=True, exist_ok=True)
            fp = out_dir / f"output-{self._state['run_id']}.md"
            fp.write_text(text, encoding="utf-8")
        return {"path": str(fp)}

    def read_full_log(self, agent_id: str) -> str:
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                return ""
            tid = a.get("task_id") or ""
            if tid:
                lp = self.cwd / ".agent-orch" / "logs" / f"{tid}.log"
                if lp.is_file():
                    return redact.redact_secrets(runner.strip_ansi(lp.read_text(encoding="utf-8", errors="replace")))
                if a.get("race_workdir"):
                    lp2 = Path(a["race_workdir"]) / ".agent-orch" / "logs" / f"{tid}.log"
                    if lp2.is_file():
                        return redact.redact_secrets(runner.strip_ansi(lp2.read_text(encoding="utf-8", errors="replace")))
            return redact.redact_secrets("\n".join(a.get("logs") or []))

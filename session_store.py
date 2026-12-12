"""Server-side session state, SSE event publisher, and Brain->Agents->comp orchestrator."""

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import threading
import time
import uuid

import brain_adapter
import comp_engine
import model_config
import runner

MAX_UI_LOG_LINES = 2000


def _now_iso() -> str:
    return time.strftime("%H:%M:%S")


def _default_agent(idx: int) -> dict:
    roles = {1: "Core", 2: "Implementer", 3: "Verifier"}
    return {
        "id": f"agent-{idx}",
        "index": idx,
        "name": f"Agent {idx}",
        "role": roles.get(idx, "Worker"),
        "model": "Auto",
        "model_used": "",
        "subtask": "",
        "target_files": [],
        "verify_cmd": "",
        "depends_on": [],
        "assigned": False,
        "status": "idle",
        "task_id": "",
        "started_at": None,
        "duration_sec": 0.0,
        "logs": [],
        "log_count": 0,
        "files_changed": [],
        "out_of_scope_files": [],
        "diff": "",
        "verify_exit_code": None,
        "verify_error": "",
        "retry_feedback": "",
        "race_workdir": "",
    }


def _discover_projects(default_cwd: Path) -> list[dict]:
    items = [{"name": default_cwd.name, "path": str(default_cwd)}]
    parent = default_cwd.parent
    if parent.is_dir():
        try:
            for p in sorted(parent.iterdir(), key=lambda x: x.name.lower()):
                if p.is_dir() and not p.name.startswith(".") and p != default_cwd:
                    if any((p / mark).exists() for mark in (".git", "pyproject.toml", "package.json", "index.html", ".agent-orch")):
                        items.append({"name": p.name, "path": str(p)})
                if len(items) >= 12:
                    break
        except OSError:
            pass
    return items


class SessionStore:
    """Thread-safe workspace state store driving Brain -> Agents -> comp -> Output + SSE."""

    def __init__(self, default_cwd: str = ".") -> None:
        self.cwd = Path(default_cwd).expanduser().resolve()
        self._lock = threading.RLock()
        self._listeners: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = set()
        self._cancel_events: dict[str, threading.Event] = {}
        self._global_cancel = threading.Event()
        self._standalone = brain_adapter.StandaloneBrainAdapter()
        self._antigravity = brain_adapter.AntigravityBrainAdapter(self._standalone)
        self._state = self._load_or_init()

    def _state_file(self) -> Path:
        return self.cwd / ".agent-orch" / "session.json"

    def _fresh_state(self) -> dict:
        cfg = runner.load_config()
        tiers = cfg.get("tiers") or {}
        return {
            "run_id": uuid.uuid4().hex[:8],
            "project_name": self.cwd.name,
            "cwd": str(self.cwd),
            "run_state": "Idle",
            "comp_mode": "split",
            "auto_approve": False,
            "brain": {
                "adapter_pref": "auto",
                "model": tiers.get("brain") or tiers.get("reasoning") or "google/gemini-3.6-flash",
                "stage": "Clarify",
                "messages": [],
                "choice_chips": [],
                "plan": None,
                "active_prompt": "",
                "link": {"available": False, "mode": "standalone", "fallback": False, "reason": "Checking..."},
            },
            "agents": [_default_agent(1), _default_agent(2), _default_agent(3)],
            "comp_result": None,
            "output": {
                "active_tab": "final",
                "final_text": "",
                "verdict": "",
                "diff": "",
                "verify_log": "",
                "staged_files": [],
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
                if isinstance(data, dict) and data.get("agents"):
                    # Recover gracefully if server restarted mid-run
                    if data.get("run_state") in ("Running", "Planning", "Comparing", "Clarifying"):
                        for a in data.get("agents") or []:
                            if a.get("status") == "running":
                                a["status"] = "stopped"
                                a["verify_error"] = "Interrupted by server restart"
                        data["run_state"] = "Idle"
                    return data
            except Exception:
                pass
        return self._fresh_state()

    def _persist(self) -> None:
        fp = self._state_file()
        fp.parent.mkdir(parents=True, exist_ok=True)
        tmp = fp.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
        tmp.replace(fp)

    def _emit(self, event: str, payload: dict) -> None:
        raw = json.dumps(payload)
        with self._lock:
            dead = []
            for loop, q in list(self._listeners):
                try:
                    loop.call_soon_threadsafe(q.put_nowait, {"event": event, "data": raw})
                except Exception:
                    dead.append((loop, q))
            for item in dead:
                self._listeners.discard(item)

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        with self._lock:
            self._listeners.add((loop, q))
        return q

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
        with self._lock:
            self._listeners.discard((loop, q))

    def _active_adapter(self) -> tuple[brain_adapter.BrainAdapter, dict]:
        pref = self._state["brain"].get("adapter_pref") or "auto"
        link = self._antigravity.check_link(str(self.cwd))
        if pref == "standalone":
            info = {"available": False, "mode": "standalone", "fallback": False, "reason": "Standalone Brain selected"}
            self._state["brain"]["link"] = info
            return self._standalone, info
        self._state["brain"]["link"] = link
        if link.get("available"):
            return self._antigravity, link
        return self._standalone, link

    def get_demo_state(self) -> dict:
        """Return deterministic rich demo state for ?demo=1 layout and overflow testing."""
        long_model = "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning-super-long-enterprise-preview-v2.5"
        long_path = "src/services/authentication/providers/very_long_nested_directory_name/oauth2_pkce_token_refresh_handler_implementation.py"
        long_logs = [f"[{i:02d}:12] [opencode] Step {i}: inspecting workspace and validating {long_path}" for i in range(1, 56)]
        rows = [
            {"id": "agent-1", "title": "OAuth PKCE handler", "role": "Core", "agent_id": "agent-1", "model": long_model, "subtask": f"Implement PKCE refresh flow in {long_path}", "target_files": [long_path], "verify_cmd": "python -m py_compile app.py", "depends_on": []},
            {"id": "agent-2", "title": "Auth API routes", "role": "Implementer", "agent_id": "agent-2", "model": "google/gemini-3.6-flash", "subtask": "Wire /login and /refresh endpoints cleanly.", "target_files": ["src/api/routes.py"], "verify_cmd": "python -m compileall -q src", "depends_on": []},
            {"id": "agent-3", "title": "Integration auth tests", "role": "Verifier", "agent_id": "agent-3", "model": "nvidia/z-ai/glm-5.3-flash", "subtask": "Verify login & token refresh endpoints via unittest.", "target_files": ["tests/test_auth_flow.py"], "verify_cmd": "python -m unittest tests/test_auth_flow.py", "depends_on": ["agent-1", "agent-2"]},
        ]
        agents = [
            {
                "id": "agent-1", "index": 1, "name": "Agent 1", "role": "Core", "model": long_model, "model_used": long_model,
                "subtask": rows[0]["subtask"], "target_files": [long_path], "verify_cmd": rows[0]["verify_cmd"], "depends_on": [],
                "assigned": True, "status": "running", "task_id": "demo1111", "started_at": time.time() - 18.4, "duration_sec": 18.4,
                "logs": long_logs, "log_count": len(long_logs), "files_changed": [long_path], "out_of_scope_files": [],
                "diff": f"diff --git a/{long_path} b/{long_path}\n--- /dev/null\n+++ b/{long_path}\n@@ -0,0 +1,4 @@\n+def refresh_pkce(token: str) -> dict:\n+    return {{'token': token, 'ok': True}}",
                "verify_exit_code": None, "verify_error": "", "retry_feedback": "", "race_workdir": "",
            },
            {
                "id": "agent-2", "index": 2, "name": "Agent 2", "role": "Implementer", "model": "google/gemini-3.6-flash", "model_used": "google/gemini-3.6-flash",
                "subtask": rows[1]["subtask"], "target_files": ["src/api/routes.py"], "verify_cmd": rows[1]["verify_cmd"], "depends_on": [],
                "assigned": True, "status": "pass", "task_id": "demo2222", "started_at": time.time() - 12.0, "duration_sec": 9.4,
                "logs": ["[00:01] Reading src/api/routes.py", "[00:05] Added /login and /refresh handlers", "[00:09] Verify compileall passed (exit 0)"],
                "log_count": 3, "files_changed": ["src/api/routes.py"], "out_of_scope_files": [],
                "diff": "diff --git a/src/api/routes.py b/src/api/routes.py\n+def login():\n+    return {'status': 'ok'}",
                "verify_exit_code": 0, "verify_error": "", "retry_feedback": "", "race_workdir": "",
            },
            {
                "id": "agent-3", "index": 3, "name": "Agent 3", "role": "Verifier", "model": "nvidia/z-ai/glm-5.3-flash", "model_used": "nvidia/z-ai/glm-5.3-flash",
                "subtask": rows[2]["subtask"], "target_files": ["tests/test_auth_flow.py"], "verify_cmd": rows[2]["verify_cmd"], "depends_on": ["agent-1", "agent-2"],
                "assigned": True, "status": "fail", "task_id": "demo3333", "started_at": time.time() - 25.0, "duration_sec": 14.2,
                "logs": ["[00:01] Writing tests/test_auth_flow.py", "[00:12] Running python -m unittest tests/test_auth_flow.py", "[00:14] FAIL: AssertionError: Expected 200 OK on /login, got 401"],
                "log_count": 3, "files_changed": ["tests/test_auth_flow.py"], "out_of_scope_files": [],
                "diff": "diff --git a/tests/test_auth_flow.py b/tests/test_auth_flow.py\n+assert resp.status == 200",
                "verify_exit_code": 1, "verify_error": "AssertionError: Expected 200 OK on /login, got 401", "retry_feedback": "Verify exited 1: Expected 200 OK on /login, got 401", "race_workdir": "",
            },
        ]
        comp = comp_engine.compare_split(str(self.cwd), agents)
        return {
            "run_id": "demo0001", "project_name": self.cwd.name, "cwd": str(self.cwd), "run_state": "Error", "comp_mode": "split", "auto_approve": False,
            "brain": {
                "adapter_pref": "auto", "model": long_model, "stage": "Review",
                "messages": [
                    {"id": "m1", "sender": "user", "text": "Implement OAuth2 PKCE refresh flow, routes, and auth integration tests.", "kind": "text", "ts": "12:10:01"},
                    {"id": "m2", "sender": "brain", "text": "Split into 3 parallel/dependent sections across Agent 1, Agent 2, and Agent 3.", "kind": "text", "ts": "12:10:04"},
                    {"id": "m3", "sender": "brain", "text": "Retry Agent 3 because: Verify exited 1: Expected 200 OK on /login, got 401", "kind": "text", "ts": "12:10:42"},
                ],
                "choice_chips": [],
                "plan": {"approved": True, "rows": rows},
                "active_prompt": "Implement OAuth2 PKCE refresh flow, routes, and auth integration tests.",
                "link": self._antigravity.check_link(str(self.cwd)),
            },
            "agents": agents,
            "comp_result": comp,
            "output": {
                "active_tab": "verdict",
                "final_text": "# Demo Output (Partial)\nAgent 2 passed; Agent 1 running; Agent 3 failed verify (401 on /login).\nUse Retry Agent 3 after verifying auth middleware.",
                "verdict": comp["summary"],
                "diff": comp["diff"],
                "verify_log": comp["verify_log"],
                "staged_files": [],
                "apply_files": [long_path, "src/api/routes.py", "tests/test_auth_flow.py"],
                "applied": False,
            },
            "attention_pane": "agent-3",
            "banner_error": {"agent_id": "agent-3", "agent_name": "Agent 3", "reason": "Verify exited 1: Expected 200 OK on /login, got 401"},
            "projects": _discover_projects(self.cwd),
            "models": model_config.list_models(refresh=False),
            "demo": True,
        }

    def get_state(self, refresh_link: bool = False) -> dict:
        with self._lock:
            if refresh_link or self._state["brain"]["link"].get("reason") == "Checking...":
                self._active_adapter()
            snap = json.loads(json.dumps(self._state))
            now = time.time()
            for a in snap["agents"]:
                if a.get("status") == "running" and a.get("started_at"):
                    a["duration_sec"] = round(max(0.0, now - float(a["started_at"])), 1)
            snap["projects"] = _discover_projects(self.cwd)
            snap["models"] = model_config.list_models(refresh=False)
            return snap

    def _add_message(self, sender: str, text: str, kind: str = "text") -> dict:
        msg = {"id": uuid.uuid4().hex[:8], "sender": sender, "text": brain_adapter.redact_secrets(text), "kind": kind, "ts": _now_iso()}
        self._state["brain"]["messages"].append(msg)
        self._state["brain"]["messages"] = self._state["brain"]["messages"][-60:]
        self._persist()
        self._emit("brain.message", {"message": msg, "link": self._state["brain"]["link"]})
        return msg

    def set_project(self, path_str: str) -> dict:
        target = Path(path_str).expanduser().resolve()
        if not target.is_dir():
            raise ValueError("Selected workspace directory does not exist")
        with self._lock:
            self.cwd = target
            self._state = self._load_or_init()
            self._active_adapter()
            self._persist()
        st = self.get_state()
        self._emit("run.state", {"run_state": st["run_state"], "brain_stage": st["brain"]["stage"], "brain_link": st["brain"]["link"]})
        return st

    def set_brain_config(self, mode: str | None = None, model: str | None = None, simulate_unlink: bool | None = None) -> dict:
        with self._lock:
            if mode in ("auto", "antigravity", "standalone"):
                self._state["brain"]["adapter_pref"] = mode
            if model and model.strip():
                self._state["brain"]["model"] = model.strip()
                model_config.set_tiers(brain=model.strip())
            if simulate_unlink is not None:
                self._antigravity.force_unlink = bool(simulate_unlink)
            _, link = self._active_adapter()
            if link.get("fallback") and mode != "standalone":
                self._add_message("system", f"Antigravity link unavailable ({link.get('reason')}). Switched to Standalone Brain ({self._state['brain']['model']}).", kind="banner")
            self._persist()
        self._emit("run.state", {"run_state": self._state["run_state"], "brain_stage": self._state["brain"]["stage"], "brain_link": link})
        return self.get_state()

    def handoff_to_antigravity(self) -> dict:
        with self._lock:
            prompt = self._state["brain"].get("active_prompt") or "Review current agent-orch run"
            comp = self._state.get("comp_result") or {}
            text = f"agent-orch workspace: {self.cwd}\nGoal: {prompt}\nVerdict: {comp.get('summary') or 'Pending'}"
        res = self._antigravity.handoff_conversation(f"agent-orch: {prompt[:40]}", text)
        with self._lock:
            if res.get("ok"):
                self._add_message("brain", f"Handed off to Antigravity conversation {res.get('conversation_id')}.", kind="info")
            else:
                self._antigravity.force_unlink = True
                _, link = self._active_adapter()
                self._add_message("system", f"Antigravity handoff failed ({res.get('error')}); staying in Standalone Brain.", kind="banner")
                self._emit("run.state", {"run_state": self._state["run_state"], "brain_stage": self._state["brain"]["stage"], "brain_link": link})
        return res

    def add_agent(self) -> dict:
        with self._lock:
            nxt = len(self._state["agents"]) + 1
            agent = _default_agent(nxt)
            self._state["agents"].append(agent)
            self._persist()
        self._emit("agent.update", {"agent": agent})
        return agent

    def set_agent_model(self, agent_id: str, model: str) -> dict | None:
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                return None
            a["model"] = model.strip() or "Auto"
            if self._state["brain"].get("plan"):
                for r in self._state["brain"]["plan"].get("rows") or []:
                    if r.get("agent_id") == agent_id:
                        r["model"] = a["model"]
            self._persist()
        self._emit("agent.update", {"agent": a})
        return a

    def set_agent_subtask(self, agent_id: str, subtask: str | None = None, title: str | None = None) -> dict | None:
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a or a.get("status") == "running":
                return None
            if subtask is not None:
                a["subtask"] = subtask
            if title is not None and title.strip():
                a["role"] = title.strip()[:24]
            self._persist()
        self._emit("agent.update", {"agent": a})
        return a

    def set_comp_mode(self, mode: str, select_winner: str | None = None) -> dict:
        with self._lock:
            if mode in ("split", "race"):
                self._state["comp_mode"] = mode
            if select_winner and self._state.get("comp_result") and self._state["comp_mode"] == "race":
                comp = comp_engine.compare_race(str(self.cwd), self._state["agents"], winner_id=select_winner)
                self._state["comp_result"] = comp
                self._state["output"]["verdict"] = comp["summary"]
                self._state["output"]["staged_files"] = [{"path": f["path"], "size": f["size"]} for f in comp.get("staged_files") or []]
                self._state["output"]["apply_files"] = [f["path"] for f in comp.get("staged_files") or []]
                self._state["output"]["applied"] = False
                self._emit("comp.result", {"comp_result": comp, "output_tab": self._state["output"]["active_tab"]})
            self._persist()
        return self.get_state()

    def submit_task(self, prompt: str, auto_approve: bool | None = None) -> dict:
        text = (prompt or "").strip()
        if not text:
            raise ValueError("Prompt cannot be empty")
        with self._lock:
            if auto_approve is not None:
                self._state["auto_approve"] = bool(auto_approve)
            self._state["run_id"] = uuid.uuid4().hex[:8]
            self._state["run_state"] = "Clarifying"
            self._state["banner_error"] = None
            self._state["attention_pane"] = "brain"
            self._state["brain"]["stage"] = "Clarify"
            self._state["brain"]["choice_chips"] = []
            self._state["brain"]["active_prompt"] = text
            self._add_message("user", text)
            adapter, link = self._active_adapter()
            comp_mode = self._state["comp_mode"]
            agents_snap = json.loads(json.dumps(self._state["agents"]))
            brain_model = self._state["brain"]["model"]
            self._persist()
        self._emit("run.state", {"run_state": "Clarifying", "brain_stage": "Clarify", "attention_pane": "brain", "brain_link": link})

        def _plan_worker() -> None:
            res = adapter.plan_prompt(text, str(self.cwd), comp_mode, agents_snap, brain_model)
            kind = res.get("kind")
            with self._lock:
                self._active_adapter()
                if kind == "trivial":
                    self._state["run_state"] = "Idle"
                    self._state["brain"]["stage"] = "Clarify"
                    self._state["brain"]["plan"] = None
                    self._add_message("brain", res.get("message") or "")
                    self._persist()
                    self._emit("run.state", {"run_state": "Idle", "brain_stage": "Clarify", "attention_pane": "", "brain_link": self._state["brain"]["link"]})
                    return
                if kind == "clarify":
                    self._state["run_state"] = "Clarifying"
                    self._state["brain"]["stage"] = "Clarify"
                    self._state["brain"]["choice_chips"] = res.get("chips") or []
                    self._state["brain"]["plan"] = None
                    self._add_message("brain", res.get("message") or "Choose how to proceed:")
                    self._persist()
                    self._emit("plan.proposed", {"plan": None, "choice_chips": self._state["brain"]["choice_chips"]})
                    self._emit("run.state", {"run_state": "Clarifying", "brain_stage": "Clarify", "attention_pane": "brain", "brain_link": self._state["brain"]["link"]})
                    return
                rows = res.get("rows") or []
                self._state["brain"]["plan"] = {"rows": rows, "approved": False}
                self._state["brain"]["stage"] = "Plan"
                self._state["run_state"] = "Planning"
                self._add_message("brain", res.get("message") or "Plan ready. Review sections or click Approve & run.")
                auto = bool(self._state.get("auto_approve"))
                self._persist()
            self._emit("plan.proposed", {"plan": self._state["brain"]["plan"], "choice_chips": []})
            self._emit("run.state", {"run_state": "Planning", "brain_stage": "Plan", "attention_pane": "brain", "brain_link": self._state["brain"]["link"]})
            if auto:
                self.approve_plan()

        threading.Thread(target=_plan_worker, daemon=True).start()
        return self.get_state()

    def approve_plan(self, rows: list[dict] | None = None, auto_approve: bool | None = None) -> dict:
        with self._lock:
            if auto_approve is not None:
                self._state["auto_approve"] = bool(auto_approve)
            plan = self._state["brain"].get("plan")
            if not plan or not plan.get("rows"):
                raise ValueError("No proposed plan to approve")
            use_rows = rows if rows else plan["rows"]
            plan["rows"] = use_rows
            plan["approved"] = True
            self._global_cancel.clear()

            # Reset agents strictly for this approved plan
            assigned_ids = {r.get("agent_id") for r in use_rows}
            for a in self._state["agents"]:
                row = next((r for r in use_rows if r.get("agent_id") == a["id"]), None)
                if row:
                    a.update({
                        "assigned": True,
                        "role": str(row.get("role") or a["role"])[:24],
                        "model": str(row.get("model") or a["model"] or "Auto"),
                        "subtask": str(row.get("subtask") or ""),
                        "target_files": list(row.get("target_files") or []),
                        "verify_cmd": str(row.get("verify_cmd") or ""),
                        "depends_on": list(row.get("depends_on") or []),
                        "status": "pending",
                        "task_id": uuid.uuid4().hex[:8],
                        "started_at": None,
                        "duration_sec": 0.0,
                        "logs": [],
                        "log_count": 0,
                        "files_changed": [],
                        "out_of_scope_files": [],
                        "diff": "",
                        "verify_exit_code": None,
                        "verify_error": "",
                        "retry_feedback": "",
                        "race_workdir": "",
                    })
                elif a["id"] not in assigned_ids:
                    a.update({"assigned": False, "status": "idle"})
            self._state["comp_result"] = None
            self._state["output"].update({"applied": False, "staged_files": [], "apply_files": [], "final_text": "", "verdict": "", "diff": "", "verify_log": ""})
            self._state["brain"]["stage"] = "Dispatch"
            self._state["run_state"] = "Running"
            self._state["attention_pane"] = "agents"
            self._state["banner_error"] = None
            self._persist()
            for a in self._state["agents"]:
                self._emit("agent.update", {"agent": a})
            self._emit("run.state", {"run_state": "Running", "brain_stage": "Dispatch", "attention_pane": "agents", "brain_link": self._state["brain"]["link"]})
            target_ids = [r.get("agent_id") for r in use_rows if r.get("agent_id")]

        threading.Thread(target=self._execute_agents, args=(target_ids, False), daemon=True).start()
        return self.get_state()

    def _run_one_agent(self, agent_id: str, extra_feedback: str = "") -> None:
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                return
            cancel_ev = threading.Event()
            self._cancel_events[agent_id] = cancel_ev
            task_id = a.get("task_id") or uuid.uuid4().hex[:8]
            chosen = a.get("model") or "Auto"
            idx = max(0, int(a.get("index", 1)) - 1)
            eff_model = model_config.resolve_auto_model(a.get("role", ""), a.get("subtask", ""), idx) if chosen == "Auto" else chosen
            spec = a.get("subtask") or ""
            if extra_feedback.strip():
                spec = f"{spec}\n\nRetry feedback:\n{extra_feedback.strip()}"
            workdir = self.cwd
            if self._state["comp_mode"] == "race":
                workdir = comp_engine.prepare_race_workdir(self.cwd, self._state["run_id"], agent_id)
            a.update({
                "assigned": True,
                "task_id": task_id,
                "model_used": eff_model,
                "status": "running",
                "started_at": time.time(),
                "duration_sec": 0.0,
                "logs": [],
                "log_count": 0,
                "verify_exit_code": None,
                "verify_error": "",
                "race_workdir": str(workdir) if self._state["comp_mode"] == "race" else "",
            })
            target_files = list(a.get("target_files") or []) or None
            verify_cmd = a.get("verify_cmd") or ""
            tier_hint = "reasoning" if "reason" in str(a.get("role", "")).lower() else "fast"
            self._persist()
            self._emit("agent.update", {"agent": a})

        def on_chunk(chunk: str) -> None:
            with self._lock:
                agent_ref = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
                if not agent_ref:
                    return
                lines = chunk.splitlines() or [chunk]
                agent_ref["logs"].extend(lines)
                agent_ref["log_count"] = int(agent_ref.get("log_count") or 0) + len(lines)
                if len(agent_ref["logs"]) > MAX_UI_LOG_LINES:
                    agent_ref["logs"] = agent_ref["logs"][-MAX_UI_LOG_LINES:]
            self._emit("agent.log", {"agent_id": agent_id, "chunk": chunk})

        merged_cancel = threading.Event()
        def _watch_cancel() -> None:
            while not merged_cancel.is_set():
                if self._global_cancel.is_set() or cancel_ev.is_set():
                    merged_cancel.set()
                    return
                time.sleep(0.15)
        threading.Thread(target=_watch_cancel, daemon=True).start()

        receipt = runner.run_worker(
            task_spec=spec,
            cwd=str(workdir),
            tier=tier_hint,
            target_files=target_files,
            verify_cmd=verify_cmd,
            task_id=task_id,
            model_override=eff_model,
            log_callback=on_chunk,
            cancel_event=merged_cancel,
        )
        merged_cancel.set()

        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if a:
                a.update({
                    "status": receipt.get("status", "fail"),
                    "duration_sec": receipt.get("duration_sec", 0.0),
                    "model_used": receipt.get("model_used") or eff_model,
                    "files_changed": receipt.get("files_changed") or [],
                    "out_of_scope_files": receipt.get("out_of_scope_files") or [],
                    "diff": receipt.get("diff_preview") or "",
                    "verify_exit_code": receipt.get("verify_exit_code"),
                    "verify_error": receipt.get("verify_error_tail") or "",
                })
                self._persist()
                self._emit("agent.update", {"agent": a})

    def _execute_agents(self, agent_ids: list[str], single_retry: bool) -> None:
        if single_retry and agent_ids:
            self._run_one_agent(agent_ids[0], self._state_retry_feedback(agent_ids[0]))
        else:
            pending = set(agent_ids)
            with ThreadPoolExecutor(max_workers=max(1, min(4, len(agent_ids)))) as pool:
                while pending and not self._global_cancel.is_set():
                    with self._lock:
                        statuses = {a["id"]: a["status"] for a in self._state["agents"]}
                        ready = []
                        blocked = []
                        for aid in list(pending):
                            ag = next((x for x in self._state["agents"] if x["id"] == aid), None)
                            deps = (ag or {}).get("depends_on") or []
                            if any(statuses.get(d) in ("fail", "error", "timeout", "stopped", "blocked") for d in deps):
                                blocked.append(ag)
                            elif all(statuses.get(d) == "pass" for d in deps):
                                ready.append(aid)
                        for b in blocked:
                            if b:
                                b["status"] = "blocked"
                                b["verify_error"] = "Blocked because an upstream agent did not pass."
                                pending.discard(b["id"])
                                self._emit("agent.update", {"agent": b})
                    if not ready:
                        break
                    futs = [pool.submit(self._run_one_agent, aid) for aid in ready]
                    for f in as_completed(futs):
                        try:
                            f.result()
                        except Exception as exc:
                            self._emit("error", {"message": brain_adapter.redact_secrets(str(exc))})
                    for aid in ready:
                        pending.discard(aid)

        self._finish_pipeline()

    def _state_retry_feedback(self, agent_id: str) -> str:
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            return str((a or {}).get("retry_feedback") or "")

    def _finish_pipeline(self) -> None:
        with self._lock:
            if self._global_cancel.is_set():
                self._state["run_state"] = "Idle"
                self._state["attention_pane"] = ""
                self._persist()
                self._emit("run.state", {"run_state": "Idle", "brain_stage": self._state["brain"]["stage"], "attention_pane": "", "brain_link": self._state["brain"]["link"]})
                return
            self._state["run_state"] = "Comparing"
            self._state["brain"]["stage"] = "Review"
            self._state["output"]["active_tab"] = "verdict"
            self._state["attention_pane"] = "output"
            self._persist()
        self._emit("run.state", {"run_state": "Comparing", "brain_stage": "Review", "attention_pane": "output", "brain_link": self._state["brain"]["link"]})

        with self._lock:
            mode = self._state["comp_mode"]
            agents_snap = json.loads(json.dumps(self._state["agents"]))
            prompt = self._state["brain"].get("active_prompt") or ""
            brain_model = self._state["brain"]["model"]
            adapter, _ = self._active_adapter()

        comp = comp_engine.compare_race(str(self.cwd), agents_snap) if mode == "race" else comp_engine.compare_split(str(self.cwd), agents_snap)

        with self._lock:
            # Prefill retry_feedback on each agent from comp verdict
            row_map = {r["agent_id"]: r for r in (comp.get("rows") or comp.get("candidates") or [])}
            for a in self._state["agents"]:
                if a["id"] in row_map and row_map[a["id"]].get("retry_feedback"):
                    a["retry_feedback"] = row_map[a["id"]]["retry_feedback"]
                    self._emit("agent.update", {"agent": a})
            self._state["comp_result"] = comp
            self._state["output"]["verdict"] = comp["summary"]
            self._state["output"]["diff"] = comp.get("diff") or ""
            self._state["output"]["verify_log"] = comp.get("verify_log") or ""
            staged = comp.get("staged_files") or []
            if mode == "race":
                apply_list = [s["path"] for s in staged]
            else:
                apply_list = [f["path"] for f in comp.get("file_table") or []]
            self._state["output"]["staged_files"] = [{"path": s["path"], "size": s["size"]} for s in staged]
            self._state["output"]["apply_files"] = apply_list
            self._state["output"]["applied"] = False
            self._persist()
        self._emit("comp.result", {"comp_result": comp, "output_tab": "verdict"})

        reaction = adapter.react_to_verdict(prompt, comp, agents_snap, brain_model)
        with self._lock:
            overall = comp.get("overall")
            self._add_message("brain", reaction.get("reaction") or comp["summary"])
            self._state["brain"]["stage"] = "Final"
            self._state["output"]["final_text"] = reaction.get("final_text") or comp["summary"]
            self._state["output"]["active_tab"] = "final"
            if overall == "PASS":
                self._state["run_state"] = "Done"
                self._state["banner_error"] = None
                self._state["attention_pane"] = "output"
            else:
                failing = comp.get("failing_agents") or []
                first = failing[0] if failing else {}
                self._state["run_state"] = "Error"
                self._state["banner_error"] = {
                    "agent_id": first.get("agent_id") or "",
                    "agent_name": first.get("name") or "Agent",
                    "reason": first.get("reason") or comp["summary"],
                }
                self._state["attention_pane"] = first.get("agent_id") or "output"
            self._persist()
            out_snap = dict(self._state["output"])
        self._emit("output.ready", {"output": out_snap, "run_state": self._state["run_state"], "brain_stage": "Final", "banner_error": self._state["banner_error"]})
        self._emit("run.state", {"run_state": self._state["run_state"], "brain_stage": "Final", "attention_pane": self._state["attention_pane"], "brain_link": self._state["brain"]["link"]})

    def retry_agent(self, agent_id: str, feedback: str = "") -> dict:
        with self._lock:
            a = next((x for x in self._state["agents"] if x["id"] == agent_id), None)
            if not a:
                raise ValueError(f"Unknown agent {agent_id}")
            if not (a.get("subtask") or "").strip():
                raise ValueError(f"{a['name']} has no subtask yet")
            fb = feedback.strip() or str(a.get("retry_feedback") or "")
            a["retry_feedback"] = fb
            a["task_id"] = uuid.uuid4().hex[:8]
            a["status"] = "pending"
            self._global_cancel.clear()
            self._state["run_state"] = "Running"
            self._state["brain"]["stage"] = "Dispatch"
            self._state["banner_error"] = None
            self._state["attention_pane"] = agent_id
            self._persist()
            self._emit("agent.update", {"agent": a})
            self._emit("run.state", {"run_state": "Running", "brain_stage": "Dispatch", "attention_pane": agent_id, "brain_link": self._state["brain"]["link"]})
        threading.Thread(target=self._execute_agents, args=([agent_id], True), daemon=True).start()
        return self.get_state()

    def stop(self, agent_id: str | None = None) -> dict:
        with self._lock:
            if agent_id:
                if ev := self._cancel_events.get(agent_id):
                    ev.set()
            else:
                self._global_cancel.set()
                for ev in self._cancel_events.values():
                    ev.set()
                if self._state["run_state"] in ("Clarifying", "Planning", "Running", "Comparing"):
                    self._state["run_state"] = "Idle"
                    self._state["attention_pane"] = ""
            self._persist()
        self._emit("run.state", {"run_state": self._state["run_state"], "brain_stage": self._state["brain"]["stage"], "attention_pane": self._state["attention_pane"], "brain_link": self._state["brain"]["link"]})
        return self.get_state()

    def apply_output(self, confirmed: bool) -> dict:
        if not confirmed:
            raise ValueError("Confirmation required before applying changes to workspace")
        with self._lock:
            comp = self._state.get("comp_result") or {}
            applied: list[str] = []
            if self._state["comp_mode"] == "race":
                winner_id = comp.get("winner_id")
                cand = next((c for c in comp.get("candidates") or [] if c["agent_id"] == winner_id), None)
                if not cand or not cand.get("race_workdir"):
                    raise ValueError("No winning Race candidate selected")
                staged = comp_engine.collect_staged_files(Path(cand["race_workdir"]), cand.get("files") or [])
                applied = comp_engine.apply_files(self.cwd, staged)
            else:
                applied = list(self._state["output"].get("apply_files") or [])
            self._state["output"]["applied"] = True
            self._add_message("system", f"Applied changes to workspace ({len(applied)} file(s): {', '.join(applied[:6]) or 'verified'}).")
            self._persist()
            out_snap = dict(self._state["output"])
        self._emit("output.ready", {"output": out_snap, "run_state": self._state["run_state"], "brain_stage": self._state["brain"]["stage"]})
        return {"applied": applied, "output": out_snap}

    def save_output_file(self) -> dict:
        with self._lock:
            text = self._state["output"].get("final_text") or self._state["output"].get("verdict") or "No output yet."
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
            workdir = Path(a.get("race_workdir") or self.cwd)
            tid = a.get("task_id") or ""
            if tid:
                lp = workdir / ".agent-orch" / "logs" / f"{tid}.log"
                if lp.is_file():
                    return runner.strip_ansi(lp.read_text(encoding="utf-8", errors="replace"))
            return "\n".join(a.get("logs") or [])

"""Automated backend, security, BrainAdapter, comp, and session persistence tests."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import comp_engine
import runner
import sandbox
import session_store
import ui_server


async def _asgi_call(app, method: str, path: str, body: bytes = b"", headers: dict | None = None):
    hdrs = [(b"content-type", b"application/json")] if body else []
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("ascii"), v.encode("ascii")))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": hdrs,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 7860),
    }
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status = None
    chunks = []

    async def send(msg):
        nonlocal status
        if msg["type"] == "http.response.start":
            status = msg["status"]
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    await app(scope, receive, send)
    raw = b"".join(chunks).decode("utf-8", "replace")
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


@pytest.mark.unit
class AgentOrchContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self._stores: list[session_store.SessionStore] = []
        self._extra_dirs: list[Path] = []
        self.tmp = Path(tempfile.mkdtemp(prefix="agent_orch_test_"))
        (self.tmp / "app.py").write_text("def hi():\n    return 'ok'\n", encoding="utf-8")

    def tearDown(self) -> None:
        for st in self._stores:
            try:
                st.close()
            except Exception:
                pass
        sandbox.cleanup_orphaned_worktrees(self.tmp)
        for d in self._extra_dirs:
            sandbox._rmtree_win(d)
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def _new_store(self) -> session_store.SessionStore:
        st = session_store.SessionStore(str(self.tmp))
        self._stores.append(st)
        return st

    def test_final_run_state_matches_comp_overall_contract(self) -> None:
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_DELAY": "0.02"}):
            (self.tmp / "shared.py").write_text("VAL = 0\n", encoding="utf-8")
            store1 = self._new_store()
            store1.set_brain_config(mode="standalone")

            calls1 = []

            def fake_worker_conflict(task_spec, cwd, tier="fast", target_files=None, verify_cmd="", task_id=None, model_override=None, log_callback=None, cancel_event=None, skip_verify=False, log_root=None):
                calls1.append(task_id)
                if log_callback:
                    log_callback(f"running {task_id}\n")
                # Agent 1 and Agent 2 both write to shared.py with different content to cause merge conflict
                val = "1" if "v1" in task_spec else "2"
                (Path(cwd) / "shared.py").write_text(f"VAL = {val}\n", encoding="utf-8")
                return {
                    "task_id": task_id,
                    "tier": tier,
                    "model_used": model_override or "google/gemini-3.6-flash",
                    "status": "pass",
                    "duration_sec": 0.2,
                    "files_changed": target_files or ["shared.py"],
                    "out_of_scope_files": [],
                    "diff_stat": "",
                    "diff_preview": f"+VAL = {val}",
                    "verify_exit_code": 0,
                    "verify_error_tail": "",
                    "log_path": "",
                }

            with mock.patch.object(runner, "run_worker", side_effect=fake_worker_conflict):
                with store1._lock:
                    store1._state["brain"]["active_prompt"] = "Build conflicting modules"
                    store1._state["brain"]["plan"] = {
                        "approved": False,
                        "rows": [
                            {"id": "agent-1", "title": "A1", "role": "Dev", "agent_id": "agent-1", "model": "Auto", "subtask": "Write shared.py v1", "target_files": ["shared.py"], "verify_cmd": "", "depends_on": []},
                            {"id": "agent-2", "title": "A2", "role": "Dev", "agent_id": "agent-2", "model": "Auto", "subtask": "Write shared.py v2", "target_files": ["shared.py"], "verify_cmd": "", "depends_on": []},
                        ],
                    }
                store1.approve_plan()
                cur1 = store1.wait_for(lambda s: s["comp_result"] is not None and s["brain"]["stage"] == "Final", timeout=15.0)
                self.assertEqual(cur1["comp_result"]["overall"], "NEEDS ATTENTION")
                self.assertEqual(cur1["run_state"], "Needs attention")

                resolved = store1.resolve_conflict("shared.py", "keep_b")
                self.assertEqual(resolved["comp_result"]["overall"], "PASS")
                self.assertEqual(resolved["run_state"], "Done")

            # Store 2: FAIL -> Needs attention (not Error; Error is reserved for system failures)
            store2 = self._new_store()
            store2.set_brain_config(mode="standalone")

            def fake_worker_fail(task_spec, cwd, tier="fast", target_files=None, verify_cmd="", task_id=None, model_override=None, log_callback=None, cancel_event=None, skip_verify=False, log_root=None):
                if log_callback:
                    log_callback(f"running {task_id}\n")
                (Path(cwd) / "app.py").write_text("broken\n", encoding="utf-8")
                return {
                    "task_id": task_id,
                    "tier": tier,
                    "model_used": model_override or "google/gemini-3.6-flash",
                    "status": "fail",
                    "duration_sec": 0.2,
                    "files_changed": target_files or ["app.py"],
                    "out_of_scope_files": [],
                    "diff_stat": "",
                    "diff_preview": "+broken",
                    "verify_exit_code": 1,
                    "verify_error_tail": "AssertionError: failed",
                    "log_path": "",
                }

            with mock.patch.object(runner, "run_worker", side_effect=fake_worker_fail):
                with store2._lock:
                    store2._state["brain"]["active_prompt"] = "Fail task"
                    store2._state["brain"]["plan"] = {
                        "approved": False,
                        "rows": [
                            {"id": "agent-1", "title": "Failer", "role": "Dev", "agent_id": "agent-1", "model": "Auto", "subtask": "Fail", "target_files": ["app.py"], "verify_cmd": "", "depends_on": []},
                        ],
                    }
                store2.approve_plan()
                cur_fail = store2.wait_for(lambda s: s["comp_result"] is not None and s["brain"]["stage"] == "Final", timeout=15.0)
                self.assertEqual(cur_fail["comp_result"]["overall"], "FAIL")
                self.assertEqual(cur_fail["run_state"], "Needs attention")

            # System failure (e.g. Brain review failure) still sets Error
            with store2._lock:
                store2._state["brain"]["active_prompt"] = "[FAKE_BRAIN_FAIL] Fail review"
            cur_sys = store2.resend_brain_review()
            cur_sys = store2.wait_for(lambda s: s["run_state"] == "Error" and bool(s["brain"].get("review_error")), timeout=15.0)
            self.assertEqual(cur_sys["run_state"], "Error")

    def test_origin_and_secret_safety(self) -> None:
        import redact
        import safety

        store = self._new_store()
        tok = "test-launch-token-P13-987654321"
        app = ui_server.create_app(str(self.tmp), store=store, auth_token=tok)

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CSRF_TOKEN": "secret-token-xyz-999"}):
            st, body = asyncio.run(_asgi_call(app, "GET", "/api/state"))
            self.assertEqual(st, 200)
            dump = json.dumps(body)
            self.assertNotIn("secret-token-xyz-999", dump)
            self.assertNotIn(tok, dump)
            self.assertEqual(redact.redact_secrets(f"leak token={tok}"), "leak token=[REDACTED]")

            # server.lock stores token user-only and preserves it on same-PID refresh
            lock_info = safety.acquire_server_lock(self.tmp, port=7860, token=tok)
            self.assertEqual(lock_info.get("token"), tok)
            lock_refresh = safety.acquire_server_lock(self.tmp)
            self.assertEqual(lock_refresh.get("port"), 7860)
            self.assertEqual(lock_refresh.get("token"), tok)
            self.assertNotIn(tok, json.dumps(store.get_state()))

            # SSE stream /api/events must not expose token either
            async def _read_first_sse() -> str:
                chunks: list[bytes] = []
                sent = False
                done_ev = asyncio.Event()

                async def _recv():
                    nonlocal sent
                    if not sent:
                        sent = True
                        return {"type": "http.request", "body": b"", "more_body": False}
                    await done_ev.wait()
                    return {"type": "http.disconnect"}

                async def _send(msg):
                    if msg["type"] == "http.response.body" and msg.get("body"):
                        chunks.append(msg["body"])
                        done_ev.set()

                scope = {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": "GET", "scheme": "http", "path": "/api/events", "raw_path": b"/api/events",
                    "query_string": b"", "headers": [(b"host", b"127.0.0.1:7860")],
                    "client": ("127.0.0.1", 12345), "server": ("127.0.0.1", 7860),
                }
                task = asyncio.create_task(app(scope, _recv, _send))
                await asyncio.wait_for(done_ev.wait(), timeout=3.0)
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                return b"".join(chunks).decode("utf-8", "replace")

            sse_first = asyncio.run(_read_first_sse())
            self.assertIn("run.state", sse_first)
            self.assertNotIn(tok, sse_first)

            # POST/DELETE require BOTH valid Origin AND valid X-Orch-Token
            st_bad_org, _ = asyncio.run(_asgi_call(app, "POST", "/api/stop", b"{}", {"Origin": "https://evil.test", "X-Orch-Token": tok}))
            self.assertEqual(st_bad_org, 403)

            st_null_org, _ = asyncio.run(_asgi_call(app, "POST", "/api/stop", b"{}", {"Origin": "null", "X-Orch-Token": tok}))
            self.assertEqual(st_null_org, 403)

            st_no_org, _ = asyncio.run(_asgi_call(app, "POST", "/api/stop", b"{}", {"X-Orch-Token": tok}))
            self.assertEqual(st_no_org, 403)

            st_no_tok, _ = asyncio.run(_asgi_call(app, "POST", "/api/stop", b"{}", {"Origin": "http://127.0.0.1:7860"}))
            self.assertEqual(st_no_tok, 403)

            st_bad_tok, _ = asyncio.run(_asgi_call(app, "POST", "/api/stop", b"{}", {"Origin": "http://127.0.0.1:7860", "X-Orch-Token": "wrong-token"}))
            self.assertEqual(st_bad_tok, 403)

            st_del_no_tok, _ = asyncio.run(_asgi_call(app, "DELETE", "/api/agents/agent-1", b"", {"Origin": "http://127.0.0.1:7860"}))
            self.assertEqual(st_del_no_tok, 403)

            st_ok, _ = asyncio.run(_asgi_call(app, "POST", "/api/stop", b"{}", {"Origin": "http://127.0.0.1:7860", "X-Orch-Token": tok}))
            self.assertEqual(st_ok, 200)

    def test_trivial_and_ambiguous_inputs(self) -> None:
        store = self._new_store()
        store.set_brain_config(mode="standalone")

        store.submit_task("hi")
        st1 = store.wait_for(lambda s: s["run_state"] == "Idle" and len(s["brain"]["messages"]) >= 2, timeout=8.0)
        self.assertEqual(st1["run_state"], "Idle")
        self.assertIsNone(st1["brain"]["plan"])
        self.assertTrue(all(a["status"] == "idle" for a in st1["agents"]))

        store.submit_task("fix it")
        st2 = store.wait_for(lambda s: s["run_state"] == "Clarifying" and len(s["brain"]["choice_chips"]) >= 1, timeout=8.0)
        self.assertEqual(st2["run_state"], "Clarifying")
        self.assertLessEqual(len(st2["brain"]["choice_chips"]), 3)
        self.assertGreaterEqual(len(st2["brain"]["choice_chips"]), 1)

    def test_antigravity_link_fallback_on_missing_env(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            store = self._new_store()
            st = store.get_state(refresh_link=True)
            link = st["brain"]["link"]
            self.assertFalse(link["available"])
            self.assertTrue(link["fallback"])
            self.assertEqual(link["mode"], "standalone")

    def test_split_auto_flow_single_agent_retry_and_persistence(self) -> None:
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_DELAY": "0.02"}):
            store = self._new_store()
            store.set_brain_config(mode="standalone")

            calls = []

            def fake_worker(task_spec, cwd, tier="fast", target_files=None, verify_cmd="", task_id=None, model_override=None, log_callback=None, cancel_event=None, skip_verify=False, log_root=None):
                calls.append((task_id, model_override))
                if log_callback:
                    log_callback(f"running {task_id}\n")
                fail_first = len(calls) == 2  # agent-2 fails on first pass
                (Path(cwd) / "shared.py").write_text(f"VAL = {len(calls)}\n", encoding="utf-8")
                return {
                    "task_id": task_id,
                    "tier": tier,
                    "model_used": model_override or "google/gemini-3.6-flash",
                    "status": "fail" if fail_first else "pass",
                    "duration_sec": 0.2,
                    "files_changed": target_files or ["shared.py"],
                    "out_of_scope_files": [],
                    "diff_stat": "",
                    "diff_preview": f"+VAL = {len(calls)}",
                    "verify_exit_code": 1 if fail_first else 0,
                    "verify_error_tail": "AssertionError: boom" if fail_first else "",
                    "log_path": "",
                }

            with mock.patch.object(runner, "run_worker", side_effect=fake_worker):
                with store._lock:
                    store._state["brain"]["active_prompt"] = "Build two modules"
                    store._state["brain"]["plan"] = {
                        "approved": False,
                        "rows": [
                            {"id": "agent-1", "title": "Core", "role": "Core", "agent_id": "agent-1", "model": "Auto", "subtask": "Write shared.py", "target_files": ["shared.py"], "verify_cmd": "", "depends_on": []},
                            {"id": "agent-2", "title": "UI", "role": "UI", "agent_id": "agent-2", "model": "google/gemini-3.6-flash", "subtask": "Edit shared.py", "target_files": ["shared.py"], "verify_cmd": "", "depends_on": []},
                        ],
                    }
                store.approve_plan()
                cur = store.wait_for(lambda s: s["run_state"] in ("Done", "Needs attention", "Error") and s["brain"]["stage"] == "Final", timeout=15.0)
                self.assertEqual(cur["run_state"], "Needs attention")
                self.assertEqual(cur["comp_result"]["overall"], "FAIL")
                a1_task_before = cur["agents"][0]["task_id"]

                # Retrying agent-2 must NOT restart agent-1
                store.retry_agent("agent-2", "Fix assertion")
                cur2 = store.wait_for(lambda s: s["run_state"] in ("Done", "Needs attention", "Error") and len(calls) >= 3 and s["brain"]["stage"] == "Final", timeout=15.0)
                self.assertEqual(cur2["agents"][0]["task_id"], a1_task_before)
                self.assertEqual(len(calls), 3)

                # Persistence across store reload
                reloaded = session_store.SessionStore(str(self.tmp))
                self._stores.append(reloaded)
                rst = reloaded.get_state()
                self.assertEqual(rst["agents"][0]["task_id"], a1_task_before)
                self.assertIsNotNone(rst["comp_result"])

    def test_race_compare_and_confirmed_apply(self) -> None:
        r1 = comp_engine.prepare_race_workdir(self.tmp, "run1", "agent-1")
        self._extra_dirs.append(r1)
        (r1 / "winner.py").write_text("VAL = 42\n", encoding="utf-8")
        agents = [
            {"id": "agent-1", "name": "Agent 1", "assigned": True, "status": "pass", "model_used": "google/gemini-3.6-flash", "duration_sec": 2.0, "verify_exit_code": 0, "files_changed": ["winner.py"], "out_of_scope_files": [], "diff": "+VAL = 42", "race_workdir": str(r1)},
            {"id": "agent-2", "name": "Agent 2", "assigned": True, "status": "fail", "model_used": "nvidia/nemotron", "duration_sec": 3.0, "verify_exit_code": 1, "files_changed": [], "out_of_scope_files": [], "diff": "", "race_workdir": str(r1)},
        ]
        comp = comp_engine.compare_race(str(self.tmp), agents)
        self.assertEqual(comp["winner_id"], "agent-1")
        self.assertEqual(comp["candidates"][0]["rank"], 1)

        store = self._new_store()
        with store._lock:
            store._state["comp_mode"] = "race"
            store._state["comp_result"] = comp
        with self.assertRaises(ValueError):
            store.apply_output(confirmed=False)
        res = store.apply_output(confirmed=True)
        self.assertIn("winner.py", res["applied"])
        self.assertEqual((self.tmp / "winner.py").read_text(encoding="utf-8"), "VAL = 42\n")


if __name__ == "__main__":
    unittest.main(verbosity=2)

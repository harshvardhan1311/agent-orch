"""Phase 3 reliability tests: auto-retry engine, backoff/caps, Race exclusion, concurrency limits, paid guard."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import failover
import model_config
import runner
import sandbox
import session_store
import ui_server


async def _asgi(app, method: str, path: str, payload: dict | None = None, headers: dict | None = None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    hdrs = [(b"content-type", b"application/json")] if payload is not None else []
    low_keys = {k.lower() for k in (headers or {})}
    if method.upper() in ("POST", "DELETE", "PUT", "PATCH"):
        if "origin" not in low_keys:
            hdrs.append((b"origin", b"http://127.0.0.1:7860"))
        tok = getattr(getattr(app, "state", None), "orch_token", "")
        if tok and "x-orch-token" not in low_keys:
            hdrs.append((b"x-orch-token", tok.encode("ascii")))
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("ascii"), v.encode("ascii")))
    raw_p, qs = (path.split("?", 1) if "?" in path else (path, ""))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": raw_p,
        "raw_path": raw_p.encode("ascii"),
        "query_string": qs.encode("ascii"),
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


def _init_git_repo(root: Path) -> None:
    subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=root, check=True, capture_output=True)
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)


@pytest.mark.e2e
class Phase3AutoRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        failover.clear_cooldowns()
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_p3_"))
        _init_git_repo(self.tmp)
        self._old_env = os.environ.copy()
        os.environ["ORCH_FAKE"] = "1"
        os.environ["ORCH_FAKE_DELAY"] = "0.03"
        os.environ.pop("ORCH_FAKE_LIMIT", None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        failover.clear_cooldowns()
        sandbox.cleanup_orphaned_worktrees(self.tmp, require_lock=False)
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def test_rate_limit_switches_model_fresh_sandbox_and_persists_history(self) -> None:
        # Simulate primary model rate limit in ORCH_FAKE_LIMIT -> automatic switch + fresh log + persisted attempt_history
        os.environ["ORCH_FAKE_LIMIT"] = "google/gemini-3.5-flash-lite:rate_limit:retry_after=41"
        st = session_store.SessionStore(self.tmp)
        loop = asyncio.new_event_loop()
        q = st.subscribe(loop)
        try:
            with st._lock:
                st._state["brain"]["active_prompt"] = "Write helper safely"
                st._state["brain"]["plan"] = {
                    "approved": False,
                    "rows": [
                        {
                            "id": "agent-1",
                            "title": "Helper",
                            "role": "Core",
                            "tier": "fast",
                            "agent_id": "agent-1",
                            "model": "google/gemini-3.5-flash-lite",
                            "subtask": "Add helper file [FAKE_WRITE=helper.py:OK]",
                            "target_files": ["helper.py"],
                            "verify_cmd": "",
                            "depends_on": [],
                        }
                    ],
                }
            st.approve_plan()
            done = st.wait_for(
                lambda s: s["run_state"] in ("Done", "Error") and s["brain"]["stage"] == "Final",
                timeout=30.0,
            )
            a1 = next(x for x in done["agents"] if x["id"] == "agent-1")
            self.assertEqual(a1["status"], "pass")
            self.assertEqual(a1["attempt"], 2)
            self.assertEqual(len(a1["attempt_history"]), 2)
            self.assertEqual(a1["attempt_history"][0]["model"], "google/gemini-3.5-flash-lite")
            self.assertEqual(a1["attempt_history"][0]["failure_kind"], "rate_limit")
            self.assertNotEqual(a1["attempt_history"][1]["model"], "google/gemini-3.5-flash-lite")
            self.assertEqual(a1["attempt_history"][1]["status"], "pass")
            t0 = a1["attempt_history"][0]["task_id"]
            t1 = a1["attempt_history"][1]["task_id"]
            self.assertNotEqual(t0, t1)
            self.assertTrue((self.tmp / ".agent-orch" / "logs" / f"{t0}.log").is_file())
            self.assertTrue((self.tmp / ".agent-orch" / "logs" / f"{t1}.log").is_file())
            self.assertIn("helper.py", a1["files_changed"])

            # Verify agent.retry SSE emitted with expected payload
            loop.run_until_complete(asyncio.sleep(0.05))
            emitted = []
            while not q.empty():
                emitted.append(q.get_nowait())
            retry_evts = [json.loads(e["data"]) for e in emitted if e.get("event") == "agent.retry"]
            self.assertTrue(retry_evts)
            self.assertEqual(retry_evts[0]["agent"], "agent-1")
            self.assertEqual(retry_evts[0]["attempt"], 2)
            self.assertEqual(retry_evts[0]["from"], "google/gemini-3.5-flash-lite")
            self.assertEqual(retry_evts[0]["to"], a1["attempt_history"][1]["model"])

            # Verify reload / page refresh preserves attempt_history
            st.close()
            st2 = session_store.SessionStore(self.tmp)
            try:
                reloaded = st2.get_state()
                a1_r = next(x for x in reloaded["agents"] if x["id"] == "agent-1")
                self.assertEqual(len(a1_r["attempt_history"]), 2)
                self.assertEqual(a1_r["attempt"], 2)
            finally:
                st2.close()
        finally:
            st.unsubscribe(loop, q)
            loop.close()
            st.close()

    def test_timeout_retries_once_at_1_5x_then_stops_with_suggestions_and_verify_not_retried(self) -> None:
        cfg = {
            "timeouts": {"fast": 10, "reasoning": 20, "brain": 30, "optimizer": 20},
            "idle_timeout_sec": 120,
            "retry": {
                "auto": True,
                "max_attempts_per_agent": 4,
                "max_retries_per_run": 8,
                "backoff": {"base_sec": 1, "max_sec": 5},
                "rate_limit": {"prefer_switch": True, "wait_if_no_alternative_max_sec": 5},
                "timeout": {"retries": 1, "timeout_multiplier": 1.5, "switch_model": True},
                "brain_driven": {"enabled": False, "max": 2},
            },
            "chains": {"fast": ["m/first", "m/second", "m/third"]},
        }
        seen_calls: list[tuple[str, str | None, int | None]] = []

        def fake_worker(task_spec, cwd, tier="fast", target_files=None, verify_cmd="", task_id=None, model_override=None, log_callback=None, cancel_event=None, log_root=None, timeout_sec=None, idle_timeout_sec=None, activity_callback=None):
            seen_calls.append((task_id, model_override, timeout_sec))
            if "verify fail" in task_spec:
                return {"task_id": task_id, "tier": tier, "model_used": model_override, "status": "fail", "duration_sec": 0.1, "verify_exit_code": 1, "verify_error_tail": "AssertionError"}
            if "auth fail" in task_spec:
                if model_override == "m/first":
                    return {"task_id": task_id, "tier": tier, "model_used": model_override, "status": "fail", "duration_sec": 0.1, "verify_exit_code": None, "verify_error_tail": "HTTP 401 unauthorized"}
                return {"task_id": task_id, "tier": tier, "model_used": model_override, "status": "pass", "duration_sec": 0.1, "verify_exit_code": 0}
            return {"task_id": task_id, "tier": tier, "model_used": model_override, "status": "timeout", "duration_sec": 1.0, "timeout_limit": timeout_sec, "verify_exit_code": None, "verify_error_tail": "Timed out while still active"}

        with mock.patch("runner.load_config", return_value=cfg), mock.patch("runner.run_worker", side_effect=fake_worker):
            st = session_store.SessionStore(self.tmp)
            try:
                with st._lock:
                    st._state["brain"]["active_prompt"] = "Test timeout & auth & verify"
                    st._state["brain"]["plan"] = {
                        "approved": False,
                        "rows": [
                            {"id": "agent-1", "title": "Timeout", "role": "Core", "tier": "fast", "agent_id": "agent-1", "model": "m/first", "subtask": "timeout task", "target_files": [], "verify_cmd": "", "depends_on": []},
                            {"id": "agent-2", "title": "Verify", "role": "Core", "tier": "fast", "agent_id": "agent-2", "model": "m/first", "subtask": "verify fail task", "target_files": [], "verify_cmd": "", "depends_on": []},
                            {"id": "agent-3", "title": "Auth", "role": "Core", "tier": "fast", "agent_id": "agent-3", "model": "m/first", "subtask": "auth fail task", "target_files": [], "verify_cmd": "", "depends_on": []},
                        ],
                    }
                st.approve_plan()
                done = st.wait_for(lambda s: s["run_state"] in ("Done", "Needs attention", "Error") and s["brain"]["stage"] == "Final", timeout=20.0)

                a1 = next(x for x in done["agents"] if x["id"] == "agent-1")
                a2 = next(x for x in done["agents"] if x["id"] == "agent-2")
                a3 = next(x for x in done["agents"] if x["id"] == "agent-3")

                # Timeout retries ONCE with 1.5x (10 -> 15) and switched model, then stops on 2nd timeout with suggestions
                self.assertEqual(len(a1["attempt_history"]), 2)
                self.assertEqual(a1["attempt_history"][0]["model"], "m/first")
                self.assertEqual(a1["attempt_history"][1]["model"], "m/second")
                self.assertEqual(a1["timeout_limit"], 15)
                self.assertEqual(a1["status"], "timeout")
                self.assertTrue(any("Split" in s for s in a1["suggestions"]))

                # Verify failed is NOT infra-retried (only 1 attempt)
                self.assertEqual(len(a2["attempt_history"]), 1)
                self.assertEqual(a2["failure_kind"], "verify_failed")

                # Auth failure switches model automatically and passes on m/second
                self.assertEqual(len(a3["attempt_history"]), 2)
                self.assertEqual(a3["status"], "pass")
                self.assertNotEqual(a3["model_used"], "m/first")
            finally:
                st.close()

    def test_wait_then_retry_and_stop_cancels_pending_timer(self) -> None:
        cfg = {
            "timeouts": {"fast": 30, "brain": 30},
            "idle_timeout_sec": 30,
            "retry": {
                "auto": True,
                "max_attempts_per_agent": 3,
                "max_retries_per_run": 8,
                "backoff": {"base_sec": 1, "max_sec": 5},
                "rate_limit": {"prefer_switch": True, "wait_if_no_alternative_max_sec": 30},
                "timeout": {"retries": 1, "timeout_multiplier": 1.5, "switch_model": True},
                "brain_driven": {"enabled": False, "max": 2},
            },
            "chains": {"fast": ["solo/only-model"]},
            "tiers": {"fast": "solo/only-model", "brain": "solo/only-model"},
            "model_presets": {"fast": ["solo/only-model"], "reasoning": ["solo/only-model"], "brain": ["solo/only-model"]},
        }
        calls_wait: list[int] = []

        def fake_wait_then_pass(task_spec, cwd, **kwargs):
            calls_wait.append(1)
            if len(calls_wait) == 1:
                return {"task_id": kwargs.get("task_id"), "tier": "fast", "model_used": "solo/only-model", "status": "fail", "duration_sec": 0.05, "verify_exit_code": None, "verify_error_tail": "HTTP 429 rate limit; retry in 1s"}
            return {"task_id": kwargs.get("task_id"), "tier": "fast", "model_used": "solo/only-model", "status": "pass", "duration_sec": 0.05, "verify_exit_code": 0}

        with mock.patch("runner.load_config", return_value=cfg), mock.patch("runner.run_worker", side_effect=fake_wait_then_pass):
            st = session_store.SessionStore(self.tmp)
            try:
                with st._lock:
                    st._state["brain"]["active_prompt"] = "Wait test"
                    st._state["brain"]["plan"] = {
                        "approved": False,
                        "rows": [{"id": "agent-1", "title": "Wait", "role": "Core", "tier": "fast", "agent_id": "agent-1", "model": "solo/only-model", "subtask": "run", "target_files": [], "verify_cmd": "", "depends_on": []}],
                    }
                st.approve_plan()
                done = st.wait_for(lambda s: s["run_state"] == "Done" and s["brain"]["stage"] == "Final", timeout=15.0)
                self.assertEqual(len(calls_wait), 2)
                self.assertEqual(done["agents"][0]["status"], "pass")
            finally:
                st.close()

        # Now return a 20s Retry-After and call stop() during the wait -> must cancel immediately with no 2nd call
        calls_stop: list[int] = []

        def fake_long_wait(task_spec, cwd, **kwargs):
            calls_stop.append(1)
            return {"task_id": kwargs.get("task_id"), "tier": "fast", "model_used": "solo/only-model", "status": "fail", "duration_sec": 0.05, "verify_exit_code": None, "verify_error_tail": "HTTP 429 rate limit; retry in 25s"}

        failover.clear_cooldowns()
        with mock.patch("runner.load_config", return_value=cfg), mock.patch("runner.run_worker", side_effect=fake_long_wait):
            st2 = session_store.SessionStore(self.tmp)
            try:
                with st2._lock:
                    st2._state["brain"]["active_prompt"] = "Stop during wait"
                    st2._state["brain"]["plan"] = {
                        "approved": False,
                        "rows": [{"id": "agent-1", "title": "Wait", "role": "Core", "tier": "fast", "agent_id": "agent-1", "model": "solo/only-model", "subtask": "run", "target_files": [], "verify_cmd": "", "depends_on": []}],
                    }
                st2.approve_plan()
                st2.wait_for(lambda s: s["agents"][0]["status"] == "retrying", timeout=10.0)
                t0 = time.monotonic()
                st2.stop()
                time.sleep(0.25)
                self.assertLess(time.monotonic() - t0, 3.0)
                self.assertEqual(len(calls_stop), 1)
                self.assertEqual(st2.get_state()["agents"][0]["status"], "stopped")
            finally:
                st2.close()

    def test_race_exclusion_concurrency_cap_single_flight_and_paid_confirm(self) -> None:
        cfg = {
            "timeouts": {"fast": 30, "brain": 30},
            "idle_timeout_sec": 30,
            "paid_providers": ["anthropic"],
            "paid_provider_confirm": True,
            "retry": {"auto": True, "max_attempts_per_agent": 3, "max_retries_per_run": 8, "rate_limit": {"prefer_switch": True, "wait_if_no_alternative_max_sec": 1}},
            "concurrency": {"max_concurrent_per_model": 1, "max_concurrent_per_provider": 2, "limited_models": ["m/a"], "stagger_sec": 0},
            "chains": {"fast": ["prov1/a", "prov2/b", "prov3/c", "prov4/d"]},
            "model_presets": {"fast": ["prov1/a", "prov2/b", "prov3/c", "prov4/d"], "brain": ["prov4/d"]},
        }

        # 1. Acquire concurrency slot test: two threads on limited_models=["m/a"] never overlap
        active_now = [0]
        peak = [0]
        lock_t = threading.Lock()

        def slot_worker():
            with failover.acquire_model_slot("m/a", cfg=cfg):
                with lock_t:
                    active_now[0] += 1
                    peak[0] = max(peak[0], active_now[0])
                time.sleep(0.08)
                with lock_t:
                    active_now[0] -= 1

        threads = [threading.Thread(target=slot_worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(peak[0], 1)

        # 2. Race invariant + single-flight + paid confirm via UI server API
        def fake_race_worker(task_spec, cwd, **kwargs):
            m = kwargs.get("model_override")
            if m == "prov1/a":
                return {"task_id": kwargs.get("task_id"), "tier": "fast", "model_used": m, "status": "fail", "duration_sec": 0.05, "verify_exit_code": None, "verify_error_tail": "HTTP 429 rate limit exceeded"}
            return {"task_id": kwargs.get("task_id"), "tier": "fast", "model_used": m, "status": "pass", "duration_sec": 0.05, "verify_exit_code": 0}

        with mock.patch("runner.load_config", return_value=cfg), mock.patch("runner.run_worker", side_effect=fake_race_worker):
            st = session_store.SessionStore(self.tmp)
            app = ui_server.create_app(str(self.tmp), store=st)
            try:
                with st._lock:
                    st._state["comp_mode"] = "race"
                    st._state["brain"]["active_prompt"] = "Race test"
                    st._state["brain"]["plan"] = {
                        "approved": False,
                        "rows": [
                            {"id": "agent-1", "title": "R1", "role": "Core", "tier": "fast", "agent_id": "agent-1", "model": "anthropic/claude-haiku-4.5", "subtask": "do", "target_files": [], "verify_cmd": "", "depends_on": []},
                        ],
                    }
                # Paid provider blocked without confirm_paid
                code_p, body_p = asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
                self.assertEqual(code_p, 409)
                self.assertEqual(body_p.get("code"), "paid_provider")

                # Set explicit distinct Race candidate models, with agent-1 hitting 429 on prov1/a
                with st._lock:
                    st._state["brain"]["plan"]["rows"] = [
                        {"id": "agent-1", "title": "R1", "role": "Core", "tier": "fast", "agent_id": "agent-1", "model": "prov1/a", "subtask": "do", "target_files": [], "verify_cmd": "", "depends_on": []},
                        {"id": "agent-2", "title": "R2", "role": "Core", "tier": "fast", "agent_id": "agent-2", "model": "prov2/b", "subtask": "do", "target_files": [], "verify_cmd": "", "depends_on": []},
                        {"id": "agent-3", "title": "R3", "role": "Core", "tier": "fast", "agent_id": "agent-3", "model": "prov3/c", "subtask": "do", "target_files": [], "verify_cmd": "", "depends_on": []},
                    ]
                code_ok, _ = asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
                self.assertEqual(code_ok, 202)
                # Second concurrent approve_plan rejected with 409 single-flight guard
                code_dup, body_dup = asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
                self.assertEqual(code_dup, 409)
                self.assertEqual(body_dup.get("code"), "run_active")

                done = st.wait_for(lambda s: s["run_state"] == "Done" and s["brain"]["stage"] == "Final", timeout=20.0)
                used = {a["id"]: a["model_used"] for a in done["agents"] if a["assigned"]}
                # prov1/a switched directly to prov4/d (never prov2/b or prov3/c!)
                self.assertEqual(used["agent-1"], "prov4/d")
                self.assertEqual(len(set(used.values())), 3)

                # Verify Auto provider spread prefers different providers across siblings
                avoid = set()
                picked_provs = []
                for idx in range(2):
                    m = model_config.resolve_auto_model("Core", "add helper", idx, section_tier="fast", avoid_providers=avoid)
                    picked_provs.append(failover.provider_of(m))
                    avoid.add(failover.provider_of(m))
                self.assertEqual(len(set(picked_provs)), 2)
            finally:
                st.close()


if __name__ == "__main__":
    unittest.main()

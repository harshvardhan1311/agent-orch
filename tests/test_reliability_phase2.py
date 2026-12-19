"""Phase 2 reliability tests: idle vs hard timeouts, partial work capture/resume, config validation, and failover."""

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

import brain_adapter
import failover
import model_config
import optimizer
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


def _wait_until(pred, timeout_sec: float = 12.0, desc: str = "condition"):
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        val = pred()
        if val:
            return val
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting for {desc}")


@pytest.mark.unit
class FailoverUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        failover.clear_cooldowns()
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_p2_u_"))
        (self.tmp / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    def tearDown(self) -> None:
        failover.clear_cooldowns()
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def test_classify_error_and_retry_after(self) -> None:
        rl = failover.classify_error("free-tier gemini limit 15 req/min; retry in 41s sk-SecretValue1234567890", status="fail")
        self.assertEqual(rl["kind"], "rate_limit")
        self.assertEqual(rl["retry_after_sec"], 41)
        self.assertTrue(rl["infra"])
        self.assertNotIn("sk-SecretValue1234567890", rl["reason"])

        rl_m = failover.classify_error("HTTP 429 Too Many Requests. Wait: 2 min")
        self.assertEqual(rl_m["kind"], "rate_limit")
        rl_usage = failover.classify_error("Error: Free usage limit reached. Connect a provider or subscribe to OpenCode Go to keep going, or switch models.")
        self.assertEqual(rl_usage["kind"], "rate_limit")
        self.assertEqual(rl_m["retry_after_sec"], 120)

        idle = failover.classify_error("Idle timeout: no worker output for 5s", status="timeout")
        self.assertEqual(idle["kind"], "idle_timeout")
        self.assertTrue(idle["infra"])

        hard = failover.classify_error("Timed out after 180s while still active", status="timeout")
        self.assertEqual(hard["kind"], "timeout")
        self.assertTrue(hard["infra"])

        auth = failover.classify_error("HTTP 401 unauthorized invalid api key", status="fail")
        self.assertEqual(auth["kind"], "auth")
        self.assertTrue(auth["infra"])

        mnf = failover.classify_error("Error: model_not_found", status="fail")
        self.assertEqual(mnf["kind"], "model_not_found")
        self.assertTrue(mnf["infra"])

        ov = failover.classify_error("503 service unavailable overloaded; Retry after 15s")
        self.assertEqual(ov["kind"], "overloaded")
        self.assertEqual(ov["retry_after_sec"], 15)
        self.assertTrue(ov["infra"])

        vf = failover.classify_error("AssertionError in test_x", status="fail", verify_exit_code=1)
        self.assertEqual(vf["kind"], "verify_failed")
        self.assertFalse(vf["infra"])

    def test_cooldown_and_paid_guard(self) -> None:
        cfg = {
            "paid_providers": ["anthropic", "openai"],
            "paid_provider_confirm": True,
            "chains": {
                "brain": [
                    "google/gemini-3.5-flash-lite",
                    "anthropic/claude-sonnet-4",
                    "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
                ]
            },
        }
        failover.mark_cooldown("google/gemini-3.5-flash-lite", "rate_limit", retry_after_sec=41, reason="429")
        in_cd, rem, kind = failover.cooldown_info("google/gemini-3.5-flash-lite")
        self.assertTrue(in_cd)
        self.assertGreater(rem, 0)
        self.assertEqual(kind, "rate_limit")

        picked, info = failover.next_healthy_model("brain", cfg=cfg)
        self.assertEqual(picked, "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b")
        self.assertIn("anthropic/claude-sonnet-4", info["blocked_paid"])

        picked_paid, _ = failover.next_healthy_model("brain", approved_paid={"anthropic"}, cfg=cfg)
        self.assertEqual(picked_paid, "anthropic/claude-sonnet-4")

    def test_run_prompt_failover_across_brain_and_optimizer(self) -> None:
        cfg = {
            "timeouts": {"fast": 120, "reasoning": 300, "brain": 45, "optimizer": 25},
            "idle_timeout_sec": 60,
            "paid_providers": ["anthropic"],
            "paid_provider_confirm": True,
            "chains": {
                "brain": ["m/primary", "anthropic/claude-haiku-4.5", "m/backup"],
                "optimizer": ["opt/primary", "opt/backup"],
            },
        }
        seen_calls: list[tuple[str, int | None]] = []

        def fake_prompt(prompt_txt, cwd="", model="", timeout=None, cancel_event=None, idle_timeout_sec=120):
            seen_calls.append((model, timeout))
            if model in ("m/primary", "opt/primary"):
                raise RuntimeError("HTTP 429 rate limit exceeded, retry in 41s")
            if "optimizer" in prompt_txt.lower() or model == "opt/backup":
                return json.dumps({
                    "passthrough": False,
                    "task_types": ["coding"],
                    "complexity": "medium",
                    "objective": "Update app.py cleanly",
                    "essential_context": ["app.py holds VALUE"],
                    "constraints": ["keep tests passing"],
                    "assumptions": [],
                    "unresolved": [],
                    "blocking_questions": [],
                    "verbatim": ["app.py"],
                    "target_files": ["app.py"],
                    "optimized_prompt": "Modify app.py to add helper and keep tests green.",
                    "validation": ["python -m unittest"],
                    "hints": {"reasoning_depth": "low", "needs_tools_or_research": False, "parallelizable": False, "suggested_sections": 1, "suggested_mode": "split"},
                    "dropped": [],
                })
            if "RETRY_AGENT" in prompt_txt:
                return "Reviewed comp report cleanly."
            return json.dumps([
                {
                    "title": "Edit app.py",
                    "role": "Core",
                    "tier": "fast",
                    "subtask": "Update app.py carefully",
                    "target_files": ["app.py"],
                    "verify_cmd": "python -m py_compile app.py",
                    "depends_on": [],
                }
            ])

        with mock.patch("runner.load_config", return_value=cfg):
            adapter = brain_adapter.StandaloneBrainAdapter(prompt_fn=fake_prompt)
            agents = [{"id": "agent-1", "slot": 1, "name": "Agent 1", "model": "Auto"}]
            plan_res = adapter.plan_prompt("Update app.py", str(self.tmp), "split", agents, "m/primary")
            self.assertEqual(plan_res["kind"], "plan")
            self.assertEqual(plan_res["rows"][0]["title"], "Edit app.py")
            # Primary failed 429, skipped paid anthropic, succeeded on m/backup with brain timeout 45
            self.assertEqual(seen_calls[0], ("m/primary", 45))
            self.assertEqual(seen_calls[1], ("m/backup", 45))

            failover.clear_cooldowns()
            seen_calls.clear()
            rev = adapter.review(
                {
                    "mode": "split",
                    "overall": "PASS",
                    "summary": "All good",
                    "candidates": [],
                    "conflicts": [],
                    "risks": [],
                },
                "Update app.py",
                agents,
                model="m/primary",
                cwd=str(self.tmp),
            )
            self.assertTrue(rev["ok"])
            self.assertIn("Reviewed", rev["final_text"])
            self.assertIn("m/backup", rev["engine"])
            self.assertIsNone(rev["retry_agent_id"])

            failover.clear_cooldowns()
            seen_calls.clear()
            with mock.patch("model_config.resolve_optimizer_model", return_value="opt/primary"):
                opt_res = optimizer.optimize_prompt(
                    "Long detailed prompt: " + ("implement feature safely in app.py " * 15),
                    str(self.tmp),
                    mode="always",
                    timeout_override=25,
                    prompt_fn=fake_prompt,
                )
            self.assertEqual(opt_res["status"], "done")
            self.assertEqual(seen_calls[0], ("opt/primary", 25))
            self.assertEqual(seen_calls[1], ("opt/backup", 25))


@pytest.mark.e2e
class Phase2TimeoutAndPartialTests(unittest.TestCase):
    def setUp(self) -> None:
        failover.clear_cooldowns()
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_p2_e2e_"))
        _init_git_repo(self.tmp)
        self._old_env = os.environ.copy()
        os.environ["ORCH_FAKE"] = "1"
        os.environ["ORCH_FAKE_DELAY"] = "0.05"
        os.environ.pop("ORCH_FAKE_LIMIT", None)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        failover.clear_cooldowns()
        sandbox.cleanup_orphaned_worktrees(self.tmp, require_lock=False)
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def test_idle_vs_hard_timeout_fake_worker(self) -> None:
        t0 = time.monotonic()
        res_idle = runner.run_worker(
            task_spec="Simulate silent hang [FAKE_HANG]",
            cwd=str(self.tmp),
            tier="fast",
            task_id="idle1",
            timeout_sec=8,
            idle_timeout_sec=1,
            log_root=self.tmp,
        )
        dt_idle = time.monotonic() - t0
        self.assertEqual(res_idle["status"], "timeout")
        self.assertTrue(res_idle["idle_timed_out"])
        self.assertLess(dt_idle, 4.0)
        self.assertIn("Idle timeout", res_idle["verify_error_tail"])

        t1 = time.monotonic()
        res_hard = runner.run_worker(
            task_spec="Simulate continuous output past idle [FAKE_STREAM_PAST_CAP]",
            cwd=str(self.tmp),
            tier="fast",
            task_id="hard1",
            timeout_sec=3,
            idle_timeout_sec=1,
            log_root=self.tmp,
        )
        dt_hard = time.monotonic() - t1
        self.assertEqual(res_hard["status"], "timeout")
        self.assertFalse(res_hard["idle_timed_out"])
        self.assertGreaterEqual(dt_hard, 2.7)
        self.assertIn("Timed out after 3s while still active", res_hard["verify_error_tail"])

    def test_timeout_validation_and_partial_work_capture_resume(self) -> None:
        st = session_store.SessionStore(self.tmp)
        app = ui_server.create_app(str(self.tmp), store=st)
        try:
            # Configure short timeouts & idle timeout via API
            code, _ = asyncio.run(_asgi(app, "POST", "/api/brain/config", {
                "timeouts": {"fast": 6, "reasoning": 12, "brain": 30, "optimizer": 15},
                "idle_timeout_sec": 1,
                "resume_partial": "ask",
                "optimizer_mode": "off",
            }))
            self.assertEqual(code, 200)

            # Invalid timeout settings rejected with 400
            code, err = asyncio.run(_asgi(app, "POST", "/api/brain/config", {"timeouts": {"fast": 1}}))
            self.assertEqual(code, 400)
            self.assertIn("error", err)

            code, _ = asyncio.run(_asgi(app, "POST", "/api/brain/config", {"idle_timeout_sec": -1}))
            self.assertEqual(code, 400)

            code, _ = asyncio.run(_asgi(app, "POST", "/api/brain/config", {"resume_partial": "invalid_policy"}))
            self.assertEqual(code, 400)

            # Per-agent timeout endpoint validation
            code, ok_t = asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/timeout", {"timeout_sec": 300}))
            self.assertEqual(code, 200)
            self.assertEqual(ok_t["agent"]["timeout_override"], 300)

            code, _ = asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/timeout", {"timeout_sec": 2}))
            self.assertEqual(code, 400)

            code, ok_def = asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/timeout", {"timeout_sec": "default"}))
            self.assertEqual(code, 200)
            self.assertIsNone(ok_def["agent"]["timeout_override"])

            # Run a real Split task where Agent 1 writes wip.py then hangs until idle timeout
            asyncio.run(_asgi(app, "POST", "/api/task", {
                "prompt": "Update files across modules cleanly",
            }, headers={"X-Orch-Tab": "tab-a"}))

            plan_state = st.wait_for(
                lambda s: s["run_state"] == "Planning" and bool(s["brain"].get("plan")),
                timeout=30.0,
            )
            run_id = plan_state["run_id"]
            # Override Agent 1 subtask to simulate partial write + hang on idle_timeout=1
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/subtask", {
                "subtask": "Write wip.py then hang [FAKE_WRITE=wip.py:PARTIAL_V1][FAKE_HANG]",
            }, headers={"X-Orch-Tab": "tab-a"}))
            # Speed up retries while keeping real git worktree integration & diff capture
            for aid in ("agent-1", "agent-2", "agent-3"):
                asyncio.run(_asgi(app, "POST", f"/api/agent/{aid}/verify-cmd", {"verify_cmd": ""}))
            # Wrong tab must get 409 on timeout override during active run after approve
            asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}, headers={"X-Orch-Tab": "tab-a"}))
            code_tab, _ = asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/timeout", {"timeout_sec": 200}, headers={"X-Orch-Tab": "tab-other"}))
            self.assertEqual(code_tab, 409)

            done_state = st.wait_for(
                lambda s: s["run_state"] in ("Done", "Error", "Failed", "Needs attention")
                and s["brain"].get("stage") == "Final"
                and next(x for x in s["agents"] if x["id"] == "agent-1")["status"] == "timeout",
                timeout=30.0,
            )
            a1 = next(x for x in done_state["agents"] if x["id"] == "agent-1")
            self.assertEqual(a1["status"], "timeout")
            self.assertEqual(a1["failure_kind"], "idle_timeout")
            self.assertEqual(a1["partial_work"]["count"], 1)
            self.assertIn("wip.py", a1["partial_work"]["files"])
            # Real working tree must NOT contain wip.py yet
            self.assertFalse((self.tmp / "wip.py").exists())
            partial_run_id = a1["partial_work"]["run_id"]
            self.assertEqual(partial_run_id, done_state["run_id"])
            partial_saved = self.tmp / ".orch" / "partial" / partial_run_id / "agent-1" / "files" / "wip.py"
            self.assertTrue(partial_saved.is_file())
            self.assertIn("PARTIAL_V1", partial_saved.read_text(encoding="utf-8"))

            # Clean retry (resume_partial=False) starts without partial notice & cleans partial file in sandbox
            asyncio.run(_asgi(app, "POST", "/api/brain/config", {"idle_timeout_sec": 30}, headers={"X-Orch-Tab": "tab-a"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/subtask", {
                "subtask": "Finish without hang [FAKE_WRITE=fresh.py:CLEAN_ONLY]",
            }, headers={"X-Orch-Tab": "tab-a"}))
            code_r1, _ = asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/retry", {
                "feedback": "Clean restart",
                "resume_partial": False,
                "timeout_sec": 60,
            }, headers={"X-Orch-Tab": "tab-a"}))
            self.assertEqual(code_r1, 202)
            s_r1 = st.wait_for(
                lambda s: s["run_state"] in ("Done", "Error", "Failed", "Needs attention")
                and s["brain"].get("stage") == "Final"
                and next(x for x in s["agents"] if x["id"] == "agent-1")["status"] == "pass",
                timeout=30.0,
            )
            a1_r1 = next(x for x in s_r1["agents"] if x["id"] == "agent-1")
            self.assertNotIn("wip.py", a1_r1["files_changed"])
            self.assertNotIn("previous attempt was interrupted", "\n".join(a1_r1.get("logs") or []))

            # Create a partial work entry on ask policy, then test resume_partial=True explicitly
            asyncio.run(_asgi(app, "POST", "/api/brain/config", {"max_retries": 4, "idle_timeout_sec": 1, "resume_partial": "ask"}, headers={"X-Orch-Tab": "tab-a"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/subtask", {
                "subtask": "Second timeout [FAKE_WRITE=wip2.py:ASK_RESUME][FAKE_HANG]",
            }, headers={"X-Orch-Tab": "tab-a"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/retry", {
                "feedback": "Retry 2",
            }, headers={"X-Orch-Tab": "tab-a"}))
            st.wait_for(
                lambda s: s["run_state"] in ("Done", "Error", "Failed", "Needs attention")
                and s["brain"].get("stage") == "Final"
                and next(x for x in s["agents"] if x["id"] == "agent-1")["status"] == "timeout",
                timeout=30.0,
            )
            asyncio.run(_asgi(app, "POST", "/api/brain/config", {"idle_timeout_sec": 30}, headers={"X-Orch-Tab": "tab-a"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/subtask", {
                "subtask": "Finish with explicit partial resume [FAKE_WRITE=final3.py:DONE]",
            }, headers={"X-Orch-Tab": "tab-a"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/retry", {
                "feedback": "Retry 3",
                "resume_partial": True,
            }, headers={"X-Orch-Tab": "tab-a"}))
            s_r5 = st.wait_for(
                lambda s: s["run_state"] in ("Done", "Error", "Failed", "Needs attention")
                and s["brain"].get("stage") == "Final"
                and next(x for x in s["agents"] if x["id"] == "agent-1")["status"] == "pass",
                timeout=30.0,
            )
            a1_r5 = next(x for x in s_r5["agents"] if x["id"] == "agent-1")
            self.assertIn("wip2.py", a1_r5["files_changed"])
            self.assertIn("previous attempt was interrupted", "\n".join(a1_r5.get("logs") or []))
        finally:
            try:
                st.stop()
            except Exception:
                pass
            time.sleep(0.25)
            st.close()

    def test_resume_partial_never_and_auto_policies(self) -> None:
        # Non-git copy sandbox exercises partial work policies quickly
        plain_dir = Path(tempfile.mkdtemp(prefix="orch_p2_plain_"))
        (plain_dir / "base.txt").write_text("base\n", encoding="utf-8")
        st = session_store.SessionStore(plain_dir)
        app = ui_server.create_app(str(plain_dir), store=st)
        try:
            asyncio.run(_asgi(app, "POST", "/api/brain/config", {
                "timeouts": {"fast": 6, "brain": 30},
                "idle_timeout_sec": 1,
                "resume_partial": "never",
                "max_retries": 4,
                "optimizer_mode": "off",
            }))
            asyncio.run(_asgi(app, "POST", "/api/task", {"prompt": "Update base module safely and cleanly"}, headers={"X-Orch-Tab": "tab-p"}))
            st.wait_for(lambda s: s["run_state"] == "Planning" and bool(s["brain"].get("plan")), timeout=30.0)
            for aid in ("agent-1", "agent-2", "agent-3"):
                asyncio.run(_asgi(app, "POST", f"/api/agent/{aid}/verify-cmd", {"verify_cmd": ""}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/subtask", {"subtask": "Hang [FAKE_WRITE=keep_secret.py:WIP][FAKE_HANG]"}, headers={"X-Orch-Tab": "tab-p"}))
            asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}, headers={"X-Orch-Tab": "tab-p"}))
            st.wait_for(
                lambda s: s["run_state"] in ("Done", "Error", "Failed", "Needs attention")
                and s["brain"].get("stage") == "Final"
                and next(x for x in s["agents"] if x["id"] == "agent-1")["status"] == "timeout",
                timeout=30.0,
            )

            # Under policy="never", explicit resume_partial=True must NOT apply partial patch
            asyncio.run(_asgi(app, "POST", "/api/brain/config", {"idle_timeout_sec": 30}, headers={"X-Orch-Tab": "tab-p"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/subtask", {"subtask": "Clean pass [FAKE_WRITE=never_out.py:OK]"}, headers={"X-Orch-Tab": "tab-p"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/retry", {"feedback": "go", "resume_partial": True}, headers={"X-Orch-Tab": "tab-p"}))
            s_never = st.wait_for(
                lambda s: s["run_state"] in ("Done", "Error", "Failed", "Needs attention")
                and s["brain"].get("stage") == "Final"
                and next(x for x in s["agents"] if x["id"] == "agent-1")["status"] == "pass",
                timeout=30.0,
            )
            a1_n = next(x for x in s_never["agents"] if x["id"] == "agent-1")
            self.assertNotIn("keep_secret.py", a1_n["files_changed"])

            # Under policy="auto", omitting resume_partial MUST auto-apply partial patch
            asyncio.run(_asgi(app, "POST", "/api/brain/config", {"idle_timeout_sec": 1, "resume_partial": "auto"}, headers={"X-Orch-Tab": "tab-p"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/subtask", {"subtask": "Hang 2 [FAKE_WRITE=auto_resume.py:AUTO][FAKE_HANG]"}, headers={"X-Orch-Tab": "tab-p"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/retry", {"feedback": "fail first"}, headers={"X-Orch-Tab": "tab-p"}))
            st.wait_for(
                lambda s: s["run_state"] in ("Done", "Error", "Failed", "Needs attention")
                and s["brain"].get("stage") == "Final"
                and next(x for x in s["agents"] if x["id"] == "agent-1")["status"] == "timeout",
                timeout=30.0,
            )
            asyncio.run(_asgi(app, "POST", "/api/brain/config", {"idle_timeout_sec": 30}, headers={"X-Orch-Tab": "tab-p"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/subtask", {"subtask": "Finish 2 [FAKE_WRITE=auto_done.py:DONE]"}, headers={"X-Orch-Tab": "tab-p"}))
            asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/retry", {"feedback": "auto resume"}, headers={"X-Orch-Tab": "tab-p"}))
            s_auto = st.wait_for(
                lambda s: s["run_state"] in ("Done", "Error", "Failed", "Needs attention")
                and s["brain"].get("stage") == "Final"
                and next(x for x in s["agents"] if x["id"] == "agent-1")["status"] == "pass",
                timeout=30.0,
            )
            a1_a = next(x for x in s_auto["agents"] if x["id"] == "agent-1")
            self.assertIn("auto_resume.py", a1_a["files_changed"])
            self.assertIn("previous attempt was interrupted", "\n".join(a1_a.get("logs") or []))
        finally:
            try:
                st.stop()
            except Exception:
                pass
            time.sleep(0.2)
            st.close()
            sandbox._rmtree_win(plain_dir)


if __name__ == "__main__":
    unittest.main()

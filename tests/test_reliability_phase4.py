"""Phase 4 reliability tests: comp_report failure_kind, lenient RETRY_AGENT parser, honest fallback planner, attempt groups."""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import brain_adapter
import comp_engine
import failover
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
class Phase4ReviewAndPlannerTests(unittest.TestCase):
    def setUp(self) -> None:
        failover.clear_cooldowns()
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_p4_"))
        _init_git_repo(self.tmp)
        self._old_env = os.environ.copy()
        os.environ["ORCH_FAKE"] = "1"
        os.environ["ORCH_FAKE_DELAY"] = "0.02"

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._old_env)
        failover.clear_cooldowns()
        sandbox.cleanup_orphaned_worktrees(self.tmp, require_lock=False)
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def test_4a_comp_report_failure_kinds_and_review_tier_forwarding(self) -> None:
        agents = [
            {
                "id": "agent-1",
                "name": "Agent 1",
                "model": "Auto",
                "model_used": "google/gemini-3.5-flash-lite",
                "status": "fail",
                "failure_kind": "rate_limit",
                "attempt": 2,
                "attempt_history": [{"attempt": 1}, {"attempt": 2}],
                "partial_work": {"count": 0, "files": []},
                "verify_exit_code": None,
                "verify_error": "HTTP 429 rate limit exceeded",
                "files_changed": [],
                "out_of_scope_files": [],
                "lines_added": 0,
                "lines_deleted": 0,
                "diff": "",
            },
            {
                "id": "agent-2",
                "name": "Agent 2",
                "model": "Auto",
                "model_used": "nvidia/fast",
                "status": "timeout",
                "failure_kind": "idle_timeout",
                "attempt": 2,
                "attempt_history": [{"attempt": 1}, {"attempt": 2}],
                "partial_work": {"count": 1, "files": ["wip.py"]},
                "verify_exit_code": None,
                "verify_error": "Idle timeout after 5s",
                "files_changed": [],
                "out_of_scope_files": [],
                "lines_added": 0,
                "lines_deleted": 0,
                "diff": "",
            },
        ]
        comp = comp_engine._build_split_result(agents, [], [], "", ["no merge"], False, None)
        rep = comp_engine.build_comp_report(comp, agents, "Fix module")

        c1 = next(c for c in rep["candidates"] if c["agent_id"] == "agent-1")
        c2 = next(c for c in rep["candidates"] if c["agent_id"] == "agent-2")
        self.assertEqual(c1["failure_kind"], "rate_limit")
        self.assertEqual(c1["attempts"], 2)
        self.assertEqual(c1["partial_files"], [])
        self.assertEqual(c2["failure_kind"], "timeout")
        self.assertEqual(c2["attempts"], 2)
        self.assertEqual(c2["partial_files"], ["wip.py"])
        # Honest infra risks, NEVER blaming code verification
        risks_txt = "\n".join(rep["risks"])
        self.assertIn("rate limit", risks_txt.lower())
        self.assertIn("timed out", risks_txt.lower())
        self.assertNotIn("failed verification", risks_txt.lower())

        seen_prompt: list[str] = []

        def fake_prompt(p, cwd="", model="", timeout=None, cancel_event=None, idle_timeout_sec=120):
            seen_prompt.append(p)
            return "Both failures were infra capacity issues.\n**RETRY_AGENT: agent-2 | Needs longer reasoning run | tier=reasoning**"

        cfg = {"timeouts": {"brain": 30}, "chains": {"brain": ["m/brain"]}}
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}), mock.patch("runner.load_config", return_value=cfg), mock.patch("runner.run_prompt", side_effect=fake_prompt):
            adapter = brain_adapter.StandaloneBrainAdapter()
            rev = adapter.review(rep, "Fix module", agents, model="m/brain", cwd=str(self.tmp))
        self.assertTrue(rev["ok"])
        self.assertIn("rate_limit", seen_prompt[0])
        self.assertIn("do not blame", seen_prompt[0].lower())
        self.assertNotIn("integrated verification failed", json.dumps(rep).lower())
        self.assertEqual(rev["retry_agent_id"], "agent-2")
        self.assertEqual(rev["retry_tier"], "reasoning")

        # Verify retry_agent honors tier_hint='reasoning'
        st = session_store.SessionStore(self.tmp)
        try:
            with st._lock:
                st._state["run_id"] = "r1"
                a2 = next(x for x in st._state["agents"] if x["id"] == "agent-2")
                a2.update(assigned=True, status="timeout", tier="fast", model="google/gemini-3.5-flash-lite", subtask="Do work [FAKE_DELAY=0.01]")
            with mock.patch.object(st, "_execute_agents"):
                st.retry_agent("agent-2", "Retry with reasoning", tier_hint="reasoning")
            a2_after = next(x for x in st.get_state()["agents"] if x["id"] == "agent-2")
            self.assertEqual(a2_after["tier"], "reasoning")
            self.assertEqual(a2_after["model"], "Auto")
        finally:
            try:
                st.stop()
            except Exception:
                pass
            time.sleep(0.15)
            st.close()

    def test_4b_retry_agent_parser_all_markdown_variants(self) -> None:
        cases = [
            ("**RETRY_AGENT: agent-2 | Switch away from rate-limited model | tier=fast**", ("agent-2", "Switch away from rate-limited model", "fast")),
            ("- **retry_agent**: `agent-1` | Split module | tier=reasoning", ("agent-1", "Split module", "reasoning")),
            ("`RETRY_AGENT: agent-3 | Fix assertions | tier=same`", ("agent-3", "Fix assertions", "same")),
            ("1.   *retry_agent* :   agent-2  |  Check deps  |   TIER=REASONING  ", ("agent-2", "Check deps", "reasoning")),
            ("RETRY_AGENT: agent-1 | Simple fix", ("agent-1", "Simple fix", "")),
            ("No retry needed.", (None, "", "")),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(brain_adapter.parse_retry_agent_line(raw), expected)

        # Unknown id shown as ignored and never triggers retry
        cfg = {"timeouts": {"brain": 30}, "chains": {"brain": ["m/brain"]}}
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}), mock.patch("runner.load_config", return_value=cfg), mock.patch("runner.run_prompt", return_value="**RETRY_AGENT: agent-99 | Unknown agent | tier=fast**"):
            rev = brain_adapter.StandaloneBrainAdapter().review(
                {"mode": "split", "overall": "FAIL", "candidates": [], "conflicts": [], "risks": []},
                "Fix",
                [{"id": "agent-1", "name": "Agent 1"}],
                model="m/brain",
                cwd=str(self.tmp),
            )
        self.assertIsNone(rev["retry_agent_id"])
        self.assertEqual(rev["ignored_retry"]["agent_id"], "agent-99")

        # Reaction skips label-only headers like '**Summary**'
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}), mock.patch("runner.load_config", return_value=cfg), mock.patch("runner.run_prompt", return_value="**Summary**\n\nAgents 1 and 2 passed verification."):
            rev2 = brain_adapter.StandaloneBrainAdapter().review(
                {"mode": "split", "overall": "PASS", "candidates": [], "conflicts": [], "risks": []},
                "Fix",
                [{"id": "agent-1", "name": "Agent 1"}],
                model="m/brain",
                cwd=str(self.tmp),
            )
        self.assertIn("Agents 1 and 2 passed", rev2["reaction"])
        self.assertNotEqual(rev2["reaction"].strip(), "Summary")

    def test_4c_planner_fallback_honesty_never_auto_approves_and_retry_planning(self) -> None:
        os.environ["ORCH_FAKE"] = "0"
        cfg = {"timeouts": {"brain": 30}, "chains": {"brain": ["m/brain"]}, "tiers": {"brain": "m/brain"}}
        long_prompt = "Build API endpoints cleanly.\n" + ("Detailed context paragraph explaining edge cases. " * 18)

        # Workspace WITHOUT tests -> fallback omits 'Validation & Tests' and never pastes whole prompt raw
        with mock.patch("runner.load_config", return_value=cfg), mock.patch("runner.run_prompt", side_effect=RuntimeError("HTTP 429 rate limit")):
            st = session_store.SessionStore(self.tmp)
            app = ui_server.create_app(str(self.tmp), store=st)
            try:
                st.set_brain_config(auto_approve=True, optimizer_mode="off")
                st.submit_task(long_prompt, auto_approve=True, optimize="off")
                st_plan = st.wait_for(lambda s: s["run_state"] == "Planning" and bool(s["brain"].get("plan")), timeout=15.0)
                plan = st_plan["brain"]["plan"]
                self.assertTrue(plan["is_fallback"])
                self.assertIn("429", plan["fallback_reason"])
                self.assertIn("Omitted", plan["omitted_tests_reason"])
                # Must NEVER auto-approve fallback plans!
                self.assertFalse(plan["approved"])
                self.assertEqual(st_plan["run_state"], "Planning")
                # No test suite present -> only Core Implementation row, scoped subtask < len(long_prompt)
                self.assertEqual(len(plan["rows"]), 1)
                self.assertEqual(plan["rows"][0]["title"], "Core Implementation")
                self.assertLess(len(plan["rows"][0]["subtask"]), 400)

                # Retry planning succeeds when model responds with valid JSON
                good_plan = json.dumps([
                    {"title": "Part A", "role": "Core", "tier": "fast", "subtask": "Edit app.py", "target_files": ["app.py"], "verify_cmd": "python -m py_compile app.py", "depends_on": []},
                    {"title": "Part B", "role": "Checks", "tier": "reasoning", "subtask": "Review app.py", "target_files": ["app.py"], "verify_cmd": "python -m py_compile app.py", "depends_on": [0]},
                ])
                with mock.patch("runner.run_prompt", return_value=good_plan):
                    code_rp, _ = asyncio.run(_asgi(app, "POST", "/api/plan/retry", {}))
                    self.assertEqual(code_rp, 202)
                    st_ok = st.wait_for(
                        lambda s: s["run_state"] == "Planning" and bool(s["brain"].get("plan")) and not s["brain"]["plan"].get("is_fallback"),
                        timeout=15.0,
                    )
                    self.assertFalse(st_ok["brain"]["plan"]["is_fallback"])
                    self.assertEqual(len(st_ok["brain"]["plan"]["rows"]), 2)
            finally:
                try:
                    st.stop()
                except Exception:
                    pass
                time.sleep(0.25)
                st.close()

        # Workspace WITH tests/test_sample.py -> fallback DOES include Validation & Tests with unittest
        tests_dir = self.tmp / "tests"
        tests_dir.mkdir(exist_ok=True)
        (tests_dir / "test_sample.py").write_text("import unittest\n", encoding="utf-8")
        with mock.patch("runner.load_config", return_value=cfg), mock.patch("runner.run_prompt", return_value="not valid json at all"):
            fb_res = brain_adapter.StandaloneBrainAdapter().plan_prompt(long_prompt, str(self.tmp), "split", [{"id": "agent-1", "model": "Auto"}, {"id": "agent-2", "model": "Auto"}], "m/brain")
        self.assertTrue(fb_res["is_fallback"])
        self.assertEqual(len(fb_res["rows"]), 2)
        self.assertEqual(fb_res["rows"][1]["title"], "Validation & Tests")
        self.assertIn("unittest", fb_res["rows"][1]["verify_cmd"])

    def test_4d_one_comp_report_and_review_per_attempt_group_and_resend(self) -> None:
        st = session_store.SessionStore(self.tmp)
        app = ui_server.create_app(str(self.tmp), store=st)
        try:
            st.submit_task("Update module across components cleanly", optimize="off")
            st.wait_for(lambda s: s["run_state"] == "Planning" and bool(s["brain"].get("plan")), timeout=20.0)
            for aid in ("agent-1", "agent-2", "agent-3"):
                st.set_agent_verify_cmd(aid, "")
            st.approve_plan()
            done1 = st.wait_for(lambda s: s["run_state"] == "Done" and s["brain"]["stage"] == "Final", timeout=25.0)
            msgs1 = done1["brain"]["messages"]
            cr1 = [m for m in msgs1 if m.get("kind") == "comp_report" and m.get("attempt_group") == 1]
            rv1 = [m for m in msgs1 if m.get("kind") == "review" and m.get("attempt_group") == 1]
            self.assertEqual(len(cr1), 1)
            self.assertEqual(len(rv1), 1)

            # Resending Brain review replaces group 1 review instead of stacking duplicates
            rev_id_before = rv1[0]["id"]
            asyncio.run(_asgi(app, "POST", "/api/brain/resend", {}))
            done_resend = st.wait_for(
                lambda s: any(m.get("kind") == "review" and m.get("attempt_group") == 1 and m["id"] != rev_id_before for m in s["brain"]["messages"]),
                timeout=15.0,
            )
            rv1_after = [m for m in done_resend["brain"]["messages"] if m.get("kind") == "review" and m.get("attempt_group") == 1]
            self.assertEqual(len(rv1_after), 1)

            # Retrying creates attempt_group == 2 with its own single comp_report and single review
            st.retry_agent("agent-1", "Second pass")
            done2 = st.wait_for(
                lambda s: any(m.get("kind") == "review" and m.get("attempt_group") == 2 for m in s["brain"]["messages"]) and s["brain"]["stage"] == "Final",
                timeout=25.0,
            )
            cr2 = [m for m in done2["brain"]["messages"] if m.get("kind") == "comp_report" and m.get("attempt_group") == 2]
            rv2 = [m for m in done2["brain"]["messages"] if m.get("kind") == "review" and m.get("attempt_group") == 2]
            self.assertEqual(len(cr2), 1)
            self.assertEqual(len(rv2), 1)
            # Group 1 remained intact alongside Group 2
            self.assertEqual(len([m for m in done2["brain"]["messages"] if m.get("kind") == "comp_report" and m.get("attempt_group") == 1]), 1)
        finally:
            st.close()


if __name__ == "__main__":
    unittest.main()

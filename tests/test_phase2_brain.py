"""Phase 2 Brain connection tests: handoff-only link, non-fake review model calls, engine labels, strict RETRY_AGENT, Race selection."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import brain_adapter
import comp_engine
import runner
import safety
import sandbox
import session_store


@pytest.mark.unit
class Phase2BrainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_p2_"))
        (self.tmp / "app.py").write_text("X = 1\n", encoding="utf-8")

    def tearDown(self) -> None:
        safety.release_server_lock(self.tmp)
        sandbox.cleanup_orphaned_worktrees(self.tmp)
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def test_handoff_only_link_and_message(self) -> None:
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_LINK": "ok"}):
            store = session_store.SessionStore(str(self.tmp))
            try:
                st = store.get_state(refresh_link=True)
                link = st["brain"]["link"]
                self.assertTrue(link["available"])
                self.assertEqual(link["mode"], "handoff_only")
                self.assertTrue(link["handoff_only"])

                ho = store.handoff_to_antigravity()
                self.assertTrue(ho["ok"])
                self.assertIn("the reply appears in the IDE, not here", ho["message"])
                msgs = store.get_state()["brain"]["messages"]
                self.assertEqual(msgs[-1]["engine"], "Antigravity")
                self.assertIn("Sent to Antigravity; the reply appears in the IDE, not here", msgs[-1]["text"])
            finally:
                store.close()

    def test_non_fake_review_calls_model_and_never_uses_deterministic_fallback(self) -> None:
        adapter = brain_adapter.AntigravityBrainAdapter(brain_adapter.StandaloneBrainAdapter())
        rep = {"mode": "split", "overall": "PASS", "summary": "All ok", "candidates": []}
        agents = [{"id": "agent-1", "name": "Agent 1"}]

        # Outside ORCH_FAKE: missing model fails cleanly instead of _deterministic_review
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}, clear=False):
            with mock.patch.object(runner, "load_config", return_value={"tiers": {}}):
                res_nomod = adapter.review(rep, "Goal", agents, model="", cwd=str(self.tmp))
            self.assertFalse(res_nomod["ok"])
            self.assertEqual(res_nomod["engine"], "local fallback")

            # Outside ORCH_FAKE: empty run_prompt fails cleanly instead of _deterministic_review
            with mock.patch.object(runner, "run_prompt", return_value="   "):
                res_empty = adapter.review(rep, "Goal", agents, model="google/gemini-3.6-flash", cwd=str(self.tmp))
            self.assertFalse(res_empty["ok"])
            self.assertEqual(res_empty["engine"], "Brain (model google/gemini-3.6-flash)")

            # Outside ORCH_FAKE: real reply passes with model engine label (does not hit Antigravity CreateConversation)
            adapter._last_verified_ts = 0.0
            with mock.patch.object(adapter, "_ls_call", side_effect=[{"conversations": []}]) as ls_mock:
                with mock.patch.object(runner, "run_prompt", return_value="Looks great.\n# Details\nAll passed.") as rp_mock:
                    res_ok = adapter.review(rep, "Goal", agents, model="google/gemini-3.6-flash", cwd=str(self.tmp))
            self.assertTrue(res_ok["ok"])
            self.assertEqual(rp_mock.call_count, 1)
            self.assertEqual(res_ok["engine"], "Brain (model google/gemini-3.6-flash)")
            self.assertEqual(res_ok["link"]["mode"], "handoff_only")
            self.assertEqual(ls_mock.call_count, 1)  # Only ListConversations handshake, zero CreateConversation

    def test_strict_retry_agent_ignores_unknown_and_labels_engine(self) -> None:
        store = session_store.SessionStore(str(self.tmp))
        try:
            with store._lock:
                store._state["auto_retry"] = True
                store._state["brain"]["active_prompt"] = "Fix module"
                store._state["comp_result"] = {"mode": "split", "overall": "FAIL", "summary": "Agent failed", "failing_agents": [{"agent_id": "agent-1", "name": "Agent 1", "reason": "fail"}]}
                store._state["comp_report"] = {"mode": "split", "overall": "FAIL", "summary": "Agent failed", "candidates": []}

            with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}, clear=False):
                with mock.patch.object(runner, "run_prompt", return_value="Unknown agent requested.\nRETRY_AGENT: unknown-99 | phantom failure"):
                    with mock.patch.object(store, "retry_agent") as retry_mock:
                        store._run_brain_review_sequence()
            self.assertEqual(retry_mock.call_count, 0)
            msgs = store.get_state()["brain"]["messages"]
            self.assertTrue(any("Ignored unknown RETRY_AGENT 'unknown-99'" in m["text"] for m in msgs))
            self.assertTrue(all(m.get("engine") for m in msgs if m["sender"] in ("brain", "system")))
        finally:
            store.close()

    def test_race_use_this_one_included_in_brain_report(self) -> None:
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_REVIEW_DELAY": "0.01"}):
            store = session_store.SessionStore(str(self.tmp))
            try:
                with store._lock:
                    store._state["comp_mode"] = "race"
                    store._state["brain"]["active_prompt"] = "Write helper"
                    for idx, aid in enumerate(("agent-1", "agent-2")):
                        ag = next(a for a in store._state["agents"] if a["id"] == aid)
                        ag.update(assigned=True, status="pass", model_used=f"m/{idx+1}", duration_sec=float(idx + 1), verify_exit_code=0, files_changed=["app.py"], diff=f"+V={idx+1}")
                        store._agent_snapshots[aid] = {"app.py": f"V={idx+1}\n"}
                    comp0 = comp_engine.compare_race(str(self.tmp), [dict(a, snapshots=store._agent_snapshots.get(a["id"], {})) for a in store._state["agents"]])
                    store._state["comp_result"] = comp0

                seen_reports: list[dict] = []
                orig_review = store._standalone.review
                def spy_review(comp_report, prompt, agents, model, cwd=".", context_items=None):
                    seen_reports.append(comp_report)
                    return orig_review(comp_report, prompt, agents, model, cwd=cwd, context_items=context_items)

                with mock.patch.object(store._standalone, "review", side_effect=spy_review):
                    st = store.set_comp_mode("race", select_winner="agent-2")
                self.assertTrue(seen_reports)
                rep = seen_reports[0]
                self.assertTrue(rep["selected_by_user"])
                self.assertEqual(rep["winner_id"], "agent-2")
                self.assertEqual(rep["selected_candidate"]["agent_id"], "agent-2")
                self.assertIn("User selected via 'Use this one'", st["brain"]["messages"][-1]["text"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

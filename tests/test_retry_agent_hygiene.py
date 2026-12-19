"""Deterministic tests for Part B: RETRY_AGENT hygiene."""

import logging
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
import runner
import sandbox
import session_store


@pytest.mark.unit
class RetryAgentHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_retry_hyg_"))
        self.fake_home = self.tmp / "fake_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._home_patch = mock.patch("pathlib.Path.home", return_value=self.fake_home)
        self._home_patch.start()
        brain_adapter._SEEN_ADVISORY_RETRIES.clear()

    def tearDown(self) -> None:
        self._home_patch.stop()
        sandbox._rmtree_win(self.tmp)

    def test_pass_overall_ignores_retry_agent_and_logs_once_as_advisory(self) -> None:
        """Exact live RETRY_AGENT string on overall=PASS is ignored for retries and logged once as advisory."""
        live_line = "Summary: All checks passed.\nRETRY_AGENT: agent-2 | verify_failed | tier=reasoning"
        agents = [
            {"id": "agent-1", "name": "Agent 1"},
            {"id": "agent-2", "name": "Agent 2"},
        ]
        rep = {
            "mode": "split",
            "overall": "PASS",
            "prompt": "Fix split pipeline",
            "summary": "All 2 agent(s) merged cleanly and passed verification.",
            "candidates": [
                {"agent_id": "agent-1", "name": "Agent 1", "verify_passed": True, "failure_kind": "", "attempts": 1},
                {"agent_id": "agent-2", "name": "Agent 2", "verify_passed": True, "failure_kind": "", "attempts": 1},
            ],
            "conflicts": [],
            "risks": [],
        }

        store = session_store.SessionStore(self.tmp)
        try:
            with store._lock:
                store._state["auto_retry"] = True
                store._state["attempt_group"] = 1
                store._state["brain"]["active_prompt"] = "Fix split pipeline"
                store._state["comp_result"] = {"mode": "split", "overall": "PASS", "summary": rep["summary"], "failing_agents": []}
                store._state["comp_report"] = rep

            with self.assertLogs("agent_orch.brain", level="INFO") as logs_ctx:
                with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}, clear=False):
                    with mock.patch.object(runner, "run_prompt", return_value=live_line):
                        with mock.patch.object(store, "retry_agent") as retry_mock:
                            store._run_brain_review_sequence()
                            store._run_brain_review_sequence()

            self.assertEqual(retry_mock.call_count, 0)
            advisory_logs = [r for r in logs_ctx.output if "Advisory RETRY_AGENT ignored (comp.overall=PASS)" in r]
            self.assertEqual(len(advisory_logs), 1, f"Expected exactly 1 advisory log, got: {advisory_logs}")

            msgs = [m for m in store.get_state()["brain"]["messages"] if m.get("advisory_retry")]
            self.assertEqual(len(msgs), 1)
            self.assertIn("agent-2", msgs[0]["text"])
        finally:
            store.close()

    def test_retry_targets_actually_failed_agent_using_failure_kind_and_attempts(self) -> None:
        """Hallucinated RETRY_AGENT: agent-2 | verify_failed | tier=reasoning redirects to actual failing candidate."""
        live_line = "Verification needs a rerun.\nRETRY_AGENT: agent-2 | verify_failed | tier=reasoning"
        agents = [
            {"id": "agent-1", "name": "Agent 1"},
            {"id": "agent-2", "name": "Agent 2"},
        ]
        # Case A: agent-1 failed verify_failed, agent-2 passed (or was blocked by dependency) -> target MUST be agent-1!
        rep_a1_failed = {
            "mode": "split",
            "overall": "FAIL",
            "prompt": "Fix calc",
            "summary": "1 failing agent(s)",
            "candidates": [
                {"agent_id": "agent-1", "name": "Agent 1", "verify_passed": False, "failure_kind": "verify_failed", "attempts": 1},
                {"agent_id": "agent-2", "name": "Agent 2", "verify_passed": False, "failure_kind": "blocked_by_dependency", "attempts": 0},
            ],
            "conflicts": [],
            "risks": [],
        }
        cfg = {"timeouts": {"brain": 30}, "chains": {"brain": ["m/brain"]}}
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}, clear=False), mock.patch("runner.load_config", return_value=cfg), mock.patch.object(runner, "run_prompt", return_value=live_line):
            rev = brain_adapter.StandaloneBrainAdapter().review(rep_a1_failed, "Fix calc", agents, model="m/brain", cwd=str(self.tmp))
        self.assertEqual(rev["retry_agent_id"], "agent-1")

        # Case B: agent-2 actually failed with verify_failed -> exact agent-2 + tier=reasoning accepted
        rep_a2_failed = {
            "mode": "split",
            "overall": "FAIL",
            "prompt": "Fix calc",
            "summary": "1 failing agent(s)",
            "candidates": [
                {"agent_id": "agent-1", "name": "Agent 1", "verify_passed": True, "failure_kind": "", "attempts": 1},
                {"agent_id": "agent-2", "name": "Agent 2", "verify_passed": False, "failure_kind": "verify_failed", "attempts": 1},
            ],
            "conflicts": [],
            "risks": [],
        }
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}, clear=False), mock.patch("runner.load_config", return_value=cfg), mock.patch.object(runner, "run_prompt", return_value=live_line):
            rev2 = brain_adapter.StandaloneBrainAdapter().review(rep_a2_failed, "Fix calc", agents, model="m/brain", cwd=str(self.tmp))
        self.assertEqual(rev2["retry_agent_id"], "agent-2")
        self.assertEqual(rev2["retry_tier"], "reasoning")

        # Case C: Both failed, agent-1 passed, wait -> agent-3 (attempts=1) preferred over agent-1 (attempts=3) when Brain named passing agent-2
        agents3 = agents + [{"id": "agent-3", "name": "Agent 3"}]
        rep_attempts = {
            "mode": "split",
            "overall": "FAIL",
            "prompt": "Fix calc",
            "summary": "2 failing agent(s)",
            "candidates": [
                {"agent_id": "agent-1", "name": "Agent 1", "verify_passed": False, "failure_kind": "verify_failed", "attempts": 3},
                {"agent_id": "agent-2", "name": "Agent 2", "verify_passed": True, "failure_kind": "", "attempts": 1},
                {"agent_id": "agent-3", "name": "Agent 3", "verify_passed": False, "failure_kind": "verify_failed", "attempts": 1},
            ],
            "conflicts": [],
            "risks": [],
        }
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}, clear=False), mock.patch("runner.load_config", return_value=cfg), mock.patch.object(runner, "run_prompt", return_value=live_line):
            rev3 = brain_adapter.StandaloneBrainAdapter().review(rep_attempts, "Fix calc", agents3, model="m/brain", cwd=str(self.tmp))
        self.assertEqual(rev3["retry_agent_id"], "agent-3")


if __name__ == "__main__":
    unittest.main(verbosity=2)

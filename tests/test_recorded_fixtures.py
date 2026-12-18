"""Unit tests exercising live-path parsers and classifiers with redacted recorded fixtures."""

import json
from pathlib import Path
import unittest
from unittest import mock

import pytest

import brain_adapter
import failover
import runner

FIX_DIR = Path(__file__).resolve().parent / "fixtures" / "recorded"


@pytest.mark.unit
class RecordedFixturesTests(unittest.TestCase):
    def setUp(self) -> None:
        failover.clear_cooldowns()

    def tearDown(self) -> None:
        failover.clear_cooldowns()

    def test_recorded_rate_limit_free_usage_and_retry_after(self) -> None:
        free_txt = (FIX_DIR / "rate_limit_free_usage.log").read_text(encoding="utf-8")
        c1 = failover.classify_error(free_txt, status="fail")
        self.assertEqual(c1["kind"], "rate_limit")
        self.assertTrue(c1["infra"])

        ra_txt = (FIX_DIR / "rate_limit_retry_after.txt").read_text(encoding="utf-8")
        c2 = failover.classify_error(ra_txt, status="fail")
        self.assertEqual(c2["kind"], "rate_limit")
        self.assertEqual(c2["retry_after_sec"], 41)
        self.assertTrue(c2["infra"])

    def test_recorded_timeouts_hard_idle_and_planner(self) -> None:
        rec = json.loads((FIX_DIR / "timeout_records.json").read_text(encoding="utf-8"))
        c_hard = failover.classify_error(rec["hard_timeout_verify_error"], status="timeout")
        self.assertEqual(c_hard["kind"], "timeout")
        self.assertTrue(c_hard["infra"])

        c_idle = failover.classify_error(rec["idle_timeout_verify_error"], status="idle_timeout")
        self.assertEqual(c_idle["kind"], "idle_timeout")
        self.assertTrue(c_idle["infra"])

        c_plan = failover.classify_error(rec["planner_timeout_error"], status="fail")
        self.assertEqual(c_plan["kind"], "timeout")
        self.assertTrue(c_plan["infra"])

    def test_recorded_valid_and_markdown_wrapped_plan_via_prompt_fn(self) -> None:
        valid_raw = (FIX_DIR / "valid_plan.json").read_text(encoding="utf-8")
        md_raw = (FIX_DIR / "markdown_wrapped_plan.txt").read_text(encoding="utf-8")
        cfg = {
            "chains": {"brain": ["google/gemini-3.5-flash-lite"], "fast": ["google/gemini-3.5-flash-lite"], "reasoning": ["google/gemini-3-flash-preview"]},
            "timeouts": {"brain": 30},
            "tiers": {"fast": "google/gemini-3.5-flash-lite", "reasoning": "google/gemini-3-flash-preview"},
            "paid_providers": ["anthropic", "openai"],
        }
        agents = [
            {"id": "agent-1", "slot": 1, "name": "Agent 1", "model": "Auto"},
            {"id": "agent-2", "slot": 2, "name": "Agent 2", "model": "Auto"},
            {"id": "agent-3", "slot": 3, "name": "Agent 3", "model": "Auto"},
        ]

        with mock.patch("runner.load_config", return_value=cfg):
            for raw in (valid_raw, md_raw):
                plan_res = brain_adapter.StandaloneBrainAdapter(prompt_fn=lambda *a, **kw: raw).plan_prompt(
                    "Fix add(a, b) in calc.py and document it",
                    ".",
                    "split",
                    agents,
                    "google/gemini-3.5-flash-lite",
                )
                self.assertEqual(plan_res["kind"], "plan")
                self.assertFalse(plan_res["is_fallback"])
                self.assertEqual(len(plan_res["rows"]), 3)
                self.assertEqual(plan_res["rows"][0]["target_files"], ["calc.py"])
                self.assertEqual(plan_res["rows"][2]["depends_on"], ["agent-1"])

    def test_recorded_malformed_plan_triggers_honest_fallback(self) -> None:
        bad_raw = (FIX_DIR / "malformed_plan.txt").read_text(encoding="utf-8")
        cfg = {
            "chains": {"brain": ["google/gemini-3.5-flash-lite"]},
            "timeouts": {"brain": 30},
            "tiers": {"fast": "google/gemini-3.5-flash-lite"},
            "paid_providers": ["anthropic", "openai"],
        }
        agents = [{"id": "agent-1", "slot": 1, "name": "Agent 1", "model": "Auto"}]
        with mock.patch("runner.load_config", return_value=cfg):
            plan_res = brain_adapter.StandaloneBrainAdapter(prompt_fn=lambda *a, **kw: bad_raw).plan_prompt(
                "Fix calc.py",
                ".",
                "split",
                agents,
                "google/gemini-3.5-flash-lite",
            )
        self.assertTrue(plan_res["is_fallback"])
        self.assertIn("Invalid control character", plan_res["fallback_reason"])

    def test_recorded_retry_agent_wrapped_in_markdown_via_review_and_parser(self) -> None:
        txt = (FIX_DIR / "retry_agent_wrapped.txt").read_text(encoding="utf-8")
        live1_reply, ui_line = txt.split("\n---\n", 1)

        aid_u, reason_u, tier_u = brain_adapter.parse_retry_agent_line(ui_line)
        self.assertEqual(aid_u, "agent-1")
        self.assertFalse(reason_u.endswith("*"))
        self.assertIn("reasoning model better suited", reason_u)
        self.assertEqual(tier_u, "")

        cfg = {"chains": {"brain": ["google/gemini-3.5-flash-lite"]}, "timeouts": {"brain": 30}, "paid_providers": ["anthropic", "openai"]}
        agents = [
            {"id": "agent-1", "name": "Agent 1"},
            {"id": "agent-2", "name": "Agent 2"},
            {"id": "agent-3", "name": "Agent 3"},
        ]
        with mock.patch("runner.load_config", return_value=cfg):
            rev = brain_adapter.StandaloneBrainAdapter(prompt_fn=lambda *a, **kw: live1_reply).review(
                {"mode": "split", "overall": "FAIL", "summary": "Agent 2 failed", "candidates": [], "conflicts": [], "risks": []},
                "Fix add in calc.py",
                agents,
                "google/gemini-3.5-flash-lite",
                cwd=".",
            )
        self.assertTrue(rev["ok"])
        self.assertEqual(rev["retry_agent_id"], "agent-2")
        self.assertEqual(rev["retry_tier"], "reasoning")
        self.assertEqual(rev["retry_reason"], "verification_failed_partial_notes_update")

    def test_auth_and_retired_classifier_synthetic_patterns(self) -> None:
        # UNVERIFIED against real OpenCode stderr (no 401/403 or model_not_found wire logs archived on disk).
        c_auth = failover.classify_error("HTTP 401 Unauthorized: invalid API key", status="fail")
        self.assertEqual(c_auth["kind"], "auth")
        self.assertTrue(c_auth["infra"])

        c_ret = failover.classify_error("Error: model_not_found: deprecated/model-v1 does not exist", status="fail")
        self.assertEqual(c_ret["kind"], "model_not_found")
        self.assertTrue(c_ret["infra"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

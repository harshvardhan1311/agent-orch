"""Phase 2 adversarial unit tests for the Prompt Optimizer Fidelity Guard and Phase 1 skip/schema checks."""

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

import optimizer
import sandbox


def _parsed_template(**overrides) -> dict:
    base = {
        "passthrough": False,
        "task_types": ["coding"],
        "complexity": "medium",
        "objective": "Apply update cleanly",
        "essential_context": [],
        "constraints": ["Preserve public behavior"],
        "assumptions": [],
        "unresolved": [],
        "blocking_questions": [],
        "verbatim": [],
        "target_files": ["app.py"],
        "optimized_prompt": "Update app.py carefully.",
        "validation": ["app.py passes tests"],
        "hints": {"reasoning_depth": "medium", "needs_tools_or_research": False, "parallelizable": False, "suggested_sections": 1, "suggested_mode": "split"},
        "dropped": [],
    }
    base.update(overrides)
    return base


@pytest.mark.unit
class OptimizerFidelityGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_guard_"))
        (self.tmp / "app.py").write_text("X = 1\n", encoding="utf-8")
        (self.tmp / ".env").write_text("SECRET_KEY=abc\n", encoding="utf-8")

    def tearDown(self) -> None:
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def test_2e_adversarial_dropped_path_is_rejected(self) -> None:
        orig = "Fix token refresh timeout in src/auth/refresh.py keeping retry limit at 300ms."
        parsed = _parsed_template(
            optimized_prompt="Fix token refresh timeout keeping retry limit at 300ms.",
            dropped=[{"text": "src/auth/refresh.py", "reason": "redundant"}],
        )
        status, reason, out = optimizer.verify_fidelity(orig, parsed, self.tmp)
        self.assertEqual(status, "rejected")
        self.assertIn("path", reason.lower())
        self.assertEqual(out["optimized_prompt"], orig)

    def test_2e_adversarial_changed_number_is_rejected(self) -> None:
        orig = "Increase buffer cap in app.py from 512 KB to 2048 KB and timeout to 1500ms."
        parsed = _parsed_template(
            optimized_prompt="Increase buffer cap in app.py from 512 KB to 1024 KB and timeout to 1500ms.",
        )
        status, reason, out = optimizer.verify_fidelity(orig, parsed, self.tmp)
        self.assertEqual(status, "rejected")
        self.assertIn("number", reason.lower())
        self.assertEqual(out["optimized_prompt"], orig)

    def test_2e_adversarial_altered_version_is_rejected(self) -> None:
        orig = "Upgrade parser in app.py to match schema v2.4.1 and Python 3.12 compatibility."
        parsed = _parsed_template(
            optimized_prompt="Upgrade parser in app.py to match schema v2.4.0 and Python 3.12 compatibility.",
        )
        status, reason, out = optimizer.verify_fidelity(orig, parsed, self.tmp)
        self.assertEqual(status, "rejected")
        self.assertIn("version", reason.lower())
        self.assertEqual(out["optimized_prompt"], orig)

    def test_2e_adversarial_truncated_error_line_is_rejected(self) -> None:
        orig = (
            "Fix app.py crash seen below:\n"
            "TypeError: unsupported operand type(s) for +: 'int' and 'str'\n"
            "  at handler line 42"
        )
        parsed = _parsed_template(
            optimized_prompt="Fix app.py TypeError crash at line 42.",
        )
        status, reason, out = optimizer.verify_fidelity(orig, parsed, self.tmp)
        self.assertEqual(status, "rejected")
        self.assertIn("error", reason.lower())
        self.assertEqual(out["optimized_prompt"], orig)

    def test_2e_adversarial_reworded_quoted_string_repairs_or_rejects_by_ratio(self) -> None:
        # 1 missing non-critical out of 5 items (<= 20%) -> repaired with Verbatim details block
        orig = (
            'Update `handle_auth`, `parse_cfg`, `verify_sig`, and `emit_log` in app.py '
            'while keeping literal banner "Keep Legacy Mode".'
        )
        parsed = _parsed_template(
            optimized_prompt="Update `handle_auth`, `parse_cfg`, `verify_sig`, and `emit_log` in app.py cleanly.",
        )
        status, reason, out = optimizer.verify_fidelity(orig, parsed, self.tmp)
        self.assertEqual(status, "repaired")
        self.assertEqual(reason, "repaired (1 items)")
        self.assertIn("Verbatim details:", out["optimized_prompt"])
        self.assertIn("Keep Legacy Mode", out["optimized_prompt"])

        # > 20% missing non-critical items -> rejected and reverts to original
        orig_many = 'Update `fn_one` and `fn_two` in app.py returning "Exact Failure Payload".'
        parsed_many = _parsed_template(
            optimized_prompt="Update helper functions in app.py.",
        )
        st2, r2, out2 = optimizer.verify_fidelity(orig_many, parsed_many, self.tmp)
        self.assertEqual(st2, "rejected")
        self.assertEqual(out2["optimized_prompt"], orig_many)

    def test_2d_target_files_validation_and_secret_exclusion(self) -> None:
        orig = "Review app.py, missing_file.py, and .env."
        parsed = _parsed_template(
            optimized_prompt="Review app.py, missing_file.py, and config.",
            target_files=["app.py", "missing_file.py", ".env", "../escape.py"],
        )
        status, _, out = optimizer.verify_fidelity(orig, parsed, self.tmp)
        self.assertEqual(status, "done")
        self.assertEqual(out["target_files"], ["app.py"])
        self.assertIn("target_file not found: missing_file.py", out["unresolved"])
        self.assertFalse(any(".env" in x or "escape.py" in x for x in out["target_files"] + out["unresolved"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)

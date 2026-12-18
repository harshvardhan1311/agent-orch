"""Unit tests for `orch doctor` offline and confirmed `--live` checks."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import pytest
from typer.testing import CliRunner

import cli
import doctor
import runner
import sandbox


@pytest.mark.unit
class DoctorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_doc_test_"))
        self.ws = self.tmp / "ws"
        self.ws.mkdir(parents=True, exist_ok=True)
        self.home_mock = self.tmp / "fake_home"
        self.home_mock.mkdir(parents=True, exist_ok=True)
        self.out_dir = self.tmp / "doc_out"

    def tearDown(self) -> None:
        sandbox._rmtree_win(self.tmp)

    def test_offline_doctor_all_11_checks_redacts_secrets_and_home_git_read_only(self) -> None:
        home_git = self.home_mock / ".git"
        home_git.mkdir(parents=True, exist_ok=True)
        (home_git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

        def fake_cmd(cmd, cwd=None, timeout=8):
            joined = " ".join(str(x) for x in cmd)
            if "auth" in joined and "list" in joined:
                return 0, "Google    Google    stored\nNvidia    API key   stored\n"
            if "--version" in joined and "git" in joined:
                return 0, "git version 2.50.1"
            if "--version" in joined:
                return 0, "opencode v2.5.0"
            return 0, ""

        secret_val = "AIzaSyDoctorSecretNeverPrint1234567890"
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_LINK": "ok", "GEMINI_API_KEY": secret_val}):
            rep = doctor.run_doctor(
                cwd=self.ws,
                port=59876,
                live=False,
                out_dir=self.out_dir,
                run_cmd_fn=fake_cmd,
                home_dir=self.home_mock,
            )

        ids = [c["id"] for c in rep["checks"]]
        self.assertEqual(
            ids,
            [
                "versions", "config", "auth", "chain_models", "port",
                "workspace_git", "home_git_hazard", "stale_runtime",
                "antigravity_link", "temp_leftovers", "disk_retention",
            ],
        )
        # Never prints env values; never modifies %USERPROFILE%\.git
        written = Path(rep["report_path"]).read_text(encoding="utf-8")
        self.assertNotIn(secret_val, written)
        self.assertIn("GEMINI_API_KEY", written)
        self.assertTrue(home_git.exists())
        hazard = next(c for c in rep["checks"] if c["id"] == "home_git_hazard")
        self.assertEqual(hazard["status"], "WARN")
        self.assertIn("Antigravity", next(c for c in rep["checks"] if c["id"] == "antigravity_link")["summary"])

    def test_doctor_fail_exits_nonzero_and_live_requires_confirmation(self) -> None:
        cli_runner = CliRunner()
        # Decline live confirmation ("n\n"): probe_fn MUST NOT run
        with mock.patch.object(runner, "run_prompt", side_effect=AssertionError("Must not probe without confirmation")):
            with mock.patch("doctor.APP_ROOT", self.tmp):
                res_decline = cli_runner.invoke(
                    cli.app,
                    ["doctor", "--cwd", str(self.ws), "--live"],
                    input="n\n",
                )
        self.assertEqual(res_decline.exit_code, 0, res_decline.output)
        self.assertIn("COST & QUOTA WARNING", res_decline.output)
        self.assertIn("declined", res_decline.output)

        # Confirm live ("y\n") under ORCH_FAKE=1 controls: probes execute; [FAKE_PROMPT_FAIL] produces FAIL -> exit 1
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_PROMPT_FAIL": "1"}):
            with mock.patch("doctor.APP_ROOT", self.tmp):
                res_fail = cli_runner.invoke(
                    cli.app,
                    ["doctor", "--cwd", str(self.ws), "--live"],
                    input="y\n",
                )
        self.assertNotEqual(res_fail.exit_code, 0)
        self.assertIn("FAIL", res_fail.output)

        # Confirm live ("y\n") under healthy ORCH_FAKE=1: all chain models respond
        with mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_PROMPT_FAIL": "0"}):
            with mock.patch("doctor.APP_ROOT", self.tmp):
                res_ok = cli_runner.invoke(
                    cli.app,
                    ["doctor", "--cwd", str(self.ws), "--live"],
                    input="y\n",
                )
        self.assertEqual(res_ok.exit_code, 0, res_ok.output)
        self.assertIn("responded", res_ok.output)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Deterministic tests for Part D: .opencode/opencode.jsonc injection safety."""

import json
import os
from pathlib import Path
import shutil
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

import apply_service
import comp_engine
import runner
import safety
import sandbox
import session_store


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True
    ).stdout.strip()


def _init_repo(tmp_dir: Path, name: str = "proj") -> Path:
    repo = tmp_dir / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


_REAL_POPEN = subprocess.Popen
_REAL_WHICH = shutil.which


def _fake_popen_factory(on_spawn):
    """Build a Popen double that delegates non-opencode calls to real Popen and runs on_spawn inside injection lock."""

    class _FakeProc:
        def __init__(self, args, cwd=None, **_kw):
            import io
            self.pid = 999991
            self.args = args
            on_spawn(Path(cwd))
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("[00:01] Done\n")
            self.stderr = io.StringIO("")
            self.returncode = 0

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def _dispatch(args, *pargs, **kwargs):
        exe = str(args[0] if isinstance(args, (list, tuple)) and args else args).lower()
        if "opencode" in exe:
            return _FakeProc(args, **kwargs)
        return _REAL_POPEN(args, *pargs, **kwargs)

    return _dispatch


@pytest.mark.unit
class OpenCodeInjectionSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_fake = os.environ.get("ORCH_FAKE")
        os.environ["ORCH_FAKE"] = "1"
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_oc_inj_"))
        self.fake_home = self.tmp / "fake_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._home_patch = mock.patch("pathlib.Path.home", return_value=self.fake_home)
        self._home_patch.start()

    def tearDown(self) -> None:
        self._home_patch.stop()
        if self._old_fake is None:
            os.environ.pop("ORCH_FAKE", None)
        else:
            os.environ["ORCH_FAKE"] = self._old_fake
        sandbox._rmtree_win(self.tmp)

    def test_worktree_injection_never_touches_real_project_and_merges_restores_byte_for_byte(self) -> None:
        """Worktree injection merges existing JSONC config, keeps real project untouched, and restores exact CRLF bytes."""
        repo = _init_repo(self.tmp, "proj_merge")
        orig_text = (
            "// User custom OpenCode config\r\n"
            "{\r\n"
            '  "mcp": {"local-helper": {"command": ["echo"]}},\r\n'
            '  "permissions": [\r\n'
            '    {"action": "edit", "resource": "notes/*", "effect": "allow"}\r\n'
            "  ]\r\n"
            "}\r\n"
        )
        orig_bytes = orig_text.encode("utf-8")
        oc_fp = repo / ".opencode" / "opencode.jsonc"
        oc_fp.parent.mkdir(parents=True, exist_ok=True)
        oc_fp.write_bytes(orig_bytes)
        _git(repo, "add", ".")
        _git(repo, "commit", "-m", "add opencode cfg")

        snap = sandbox.snapshot_dirty_tree(repo, "ocmerge")
        self.assertIsNotNone(snap)
        base_c, repo_root = snap
        sb = sandbox.Sandbox.create(repo, "ocmerge", "agent-1", base_commit=base_c, repo_root=repo_root)
        observed: dict[str, object] = {}

        def _check_while_active(worker_cwd: Path) -> None:
            observed["worker_cwd"] = worker_cwd
            observed["real_bytes_during"] = oc_fp.read_bytes()
            wt_cfg = worker_cwd / ".opencode" / "opencode.jsonc"
            observed["wt_cfg_exists"] = wt_cfg.is_file()
            observed["wt_cfg_text"] = wt_cfg.read_text(encoding="utf-8")
            (worker_cwd / "mod.py").write_text("X = 1\n", encoding="utf-8")

        try:
            with mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}, clear=False):
                with mock.patch("runner.shutil.which", side_effect=lambda n: "opencode.CMD" if "opencode" in n.lower() else _REAL_WHICH(n)), \
                     mock.patch("runner.subprocess.Popen", side_effect=_fake_popen_factory(_check_while_active)), \
                     mock.patch("safety.attach_to_job"), \
                     mock.patch("safety.register_pid"), \
                     mock.patch("safety.unregister_pid"):
                    rec = runner.run_worker(
                        "Create mod.py",
                        str(sb.agent_cwd),
                        tier="fast",
                        target_files=["mod.py"],
                        verify_cmd="",
                        task_id="t1",
                        model_override="nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
                        log_root=repo,
                    )
            self.assertEqual(rec["status"], "pass")
            self.assertNotEqual(observed["worker_cwd"], repo)
            self.assertEqual(observed["real_bytes_during"], orig_bytes)
            self.assertTrue(observed["wt_cfg_exists"])
            # Merged config kept user's MCP + custom rule and appended security rules
            self.assertIn('"local-helper"', str(observed["wt_cfg_text"]))
            self.assertIn('"notes/*"', str(observed["wt_cfg_text"]))
            self.assertIn('"webfetch"', str(observed["wt_cfg_text"]))
            # Both worktree and real project match original bytes byte-for-byte after worker returns
            self.assertEqual((sb.agent_cwd / ".opencode" / "opencode.jsonc").read_bytes(), orig_bytes)
            self.assertEqual(oc_fp.read_bytes(), orig_bytes)
        finally:
            sb.cleanup(delete_branch=True)
        sandbox.cleanup_run(repo, "ocmerge")

    def test_crash_recovery_restores_and_cleans_on_next_server_start(self) -> None:
        """Killing process mid-run leaves ledger; next SessionStore startup removes injected or restores pre-existing bytes."""
        # Case A: no pre-existing .opencode/opencode.jsonc -> removed on restart
        proj_a = _init_repo(self.tmp, "crash_clean")
        script = (
            "import sys, time, pathlib\n"
            f"sys.path.insert(0, {json.dumps(str(ROOT))})\n"
            "import safety\n"
            "ctx = safety.opencode_worker_permissions(sys.argv[1], {'opencode_permission_restrict': True}, state_root=sys.argv[1])\n"
            "ctx.__enter__()\n"
            "print('READY', flush=True)\n"
            "time.sleep(60)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script, str(proj_a)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None
            line = proc.stdout.readline().strip()
            self.assertEqual(line, "READY")
            inj_fp = proj_a / ".opencode" / "opencode.jsonc"
            self.assertTrue(inj_fp.is_file())
            self.assertTrue((proj_a / ".agent-orch" / "opencode_injections.json").is_file())
        finally:
            proc.kill()
            proc.wait(timeout=5)

        store_a = session_store.SessionStore(str(proj_a))
        try:
            self.assertFalse((proj_a / ".opencode" / "opencode.jsonc").exists())
            self.assertFalse((proj_a / ".opencode").exists())
            self.assertFalse((proj_a / ".agent-orch" / "opencode_injections.json").exists())
        finally:
            store_a.close()

        # Case B: pre-existing CRLF JSONC file -> exact byte-for-byte restore on restart
        proj_b = _init_repo(self.tmp, "crash_restore")
        orig_bytes = b'// keep exact CRLF\r\n{\r\n  "mcp": {"x": 1}\r\n}\r\n'
        (proj_b / ".opencode").mkdir(parents=True, exist_ok=True)
        (proj_b / ".opencode" / "opencode.jsonc").write_bytes(orig_bytes)
        proc_b = subprocess.Popen(
            [sys.executable, "-c", script, str(proj_b)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc_b.stdout is not None
            self.assertEqual(proc_b.stdout.readline().strip(), "READY")
            self.assertTrue(safety.is_opencode_injected_path(proj_b / ".opencode" / "opencode.jsonc"))
        finally:
            proc_b.kill()
            proc_b.wait(timeout=5)

        store_b = session_store.SessionStore(str(proj_b))
        try:
            self.assertEqual((proj_b / ".opencode" / "opencode.jsonc").read_bytes(), orig_bytes)
            self.assertFalse((proj_b / ".agent-orch" / "opencode_injections.json").exists())
        finally:
            store_b.close()

    def test_injected_config_never_in_files_changed_diffs_comp_or_apply(self) -> None:
        """Even if inspected while active, injected .opencode/opencode.jsonc never enters diffs, comp_report, or Apply."""
        repo = _init_repo(self.tmp, "proj_leak")
        snap = sandbox.snapshot_dirty_tree(repo, "leak1")
        self.assertIsNotNone(snap)
        base_c, repo_root = snap
        sb = sandbox.Sandbox.create(repo, "leak1", "agent-1", base_commit=base_c, repo_root=repo_root)
        try:
            with safety.opencode_worker_permissions(sb.agent_cwd, {"opencode_permission_restrict": True}, state_root=repo):
                (sb.agent_cwd / "app.py").write_text("VALUE = 7\n", encoding="utf-8")
                git_rec = runner._collect_git_detailed(sb.agent_cwd, target_files=["app.py"], max_diff=5000)
                self.assertEqual(git_rec["files_changed"], ["app.py"])
                self.assertNotIn(".opencode/opencode.jsonc", git_rec["diff_preview"])

                mf = sandbox.capture_manifest(sb.agent_cwd)
                self.assertNotIn(".opencode/opencode.jsonc", mf)

                metrics = sb.finalize(target_files=["app.py"])
                self.assertEqual(metrics["files_changed"], ["app.py"])
                self.assertNotIn(".opencode/opencode.jsonc", metrics["diff_preview"])

            agents = [{
                "id": "agent-1",
                "name": "Agent 1",
                "assigned": True,
                "status": "pass",
                "model_used": "fake/fast",
                "verify_cmd": "",
                "verify_exit_code": 0,
                "verify_error": "",
                "files_changed": metrics["files_changed"],
                "diff": metrics["diff_preview"],
                "lines_added": metrics["lines_added"],
                "lines_deleted": metrics["lines_deleted"],
                "branch": metrics["branch"],
                "snapshots": metrics["snapshots"],
                "target_files": ["app.py"],
                "depends_on": [],
            }]
            comp = comp_engine.integrate_split(str(repo), "leak1", agents, base_commit=base_c, repo_root=repo_root)
            staged_paths = [s["path"] for s in comp["staged_files"]]
            self.assertEqual(staged_paths, ["app.py"])
            rep = comp_engine.build_comp_report(comp, agents, "Add app.py")
            self.assertNotIn(".opencode/opencode.jsonc", json.dumps(rep))

            # Even if passed into apply_service directly, injected .opencode/opencode.jsonc is blocked
            fake_injected_staged = [
                {"path": "app.py", "content": "VALUE = 7\n", "deleted": False, "size": 10},
                {"path": ".opencode/opencode.jsonc", "content": json.dumps(safety.restricted_opencode_permissions(repo)), "deleted": False, "size": 25},
            ]
            applied = apply_service.apply_files(repo, fake_injected_staged)
            self.assertEqual(applied, ["app.py"])
            self.assertFalse((repo / ".opencode" / "opencode.jsonc").exists())
        finally:
            sb.cleanup(delete_branch=True)
        sandbox.cleanup_run(repo, "leak1")

    def test_concurrent_3_agent_split_and_race_no_race_on_injected_config(self) -> None:
        """3 concurrent agents in Split and Race (and shared-cwd refcount) never race on .opencode/opencode.jsonc."""
        # 1. Shared-directory 3-thread concurrency check on opencode_worker_permissions
        shared_dir = self.tmp / "shared_oc"
        shared_dir.mkdir(parents=True, exist_ok=True)
        orig_cfg = b'{"custom": true}\n'
        (shared_dir / ".opencode").mkdir()
        (shared_dir / ".opencode" / "opencode.jsonc").write_bytes(orig_cfg)

        barrier = threading.Barrier(3, timeout=3.0)
        errors: list[Exception] = []

        def _worker_same_dir() -> None:
            try:
                with safety.opencode_worker_permissions(shared_dir, {"opencode_permission_restrict": True}, state_root=shared_dir):
                    barrier.wait()
                    txt = (shared_dir / ".opencode" / "opencode.jsonc").read_text(encoding="utf-8")
                    assert '"custom": true' in txt and '"webfetch"' in txt
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker_same_dir) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertEqual((shared_dir / ".opencode" / "opencode.jsonc").read_bytes(), orig_cfg)
        self.assertFalse((shared_dir / ".agent-orch" / "opencode_injections.json").exists())

        # 2. Full 3-agent concurrent Split & Race through SessionStore
        for mode in ("split", "race"):
            with self.subTest(mode=mode):
                repo = _init_repo(self.tmp, f"conc_{mode}")
                barrier_run = threading.Barrier(3, timeout=5.0)

                def _concurrent_worker(task_spec="", cwd="", tier="fast", target_files=None, verify_cmd="", task_id="", model_override="", **_kw):
                    with safety.opencode_worker_permissions(cwd, {"opencode_permission_restrict": True}, state_root=repo):
                        barrier_run.wait()
                        cpath = Path(cwd)
                        self.assertTrue((cpath / ".opencode" / "opencode.jsonc").is_file())
                        self.assertFalse((repo / ".opencode" / "opencode.jsonc").exists())
                        fname = (target_files or [f"f_{task_id}.py"])[0] if mode == "split" else "race_out.py"
                        (cpath / fname).write_text(f"# {task_id}\n", encoding="utf-8")
                    return {
                        "task_id": task_id,
                        "status": "pass",
                        "model_used": model_override or "fake/fast",
                        "duration_sec": 0.05,
                        "files_changed": [fname],
                        "verify_exit_code": 0,
                        "verify_error_tail": "",
                    }

                store = session_store.SessionStore(str(repo))
                try:
                    store.set_comp_mode(mode)
                    rows = [
                        {
                            "id": aid,
                            "title": f"Sec {idx+1}",
                            "role": f"Dev {idx+1}",
                            "agent_id": aid,
                            "model": "Auto",
                            "subtask": f"Write file {idx+1}",
                            "target_files": [f"m{idx+1}.py"] if mode == "split" else ["race_out.py"],
                            "verify_cmd": "",
                            "depends_on": [],
                        }
                        for idx, aid in enumerate(("agent-1", "agent-2", "agent-3"))
                    ]
                    with store._lock:
                        store._state["brain"]["active_prompt"] = f"Concurrent 3-agent {mode}"
                        store._state["brain"]["plan"] = {"rows": rows, "approved": False}
                        store._state["brain"]["stage"] = "Plan"
                        store._state["run_state"] = "Planning"
                    with mock.patch("runner.run_worker", side_effect=_concurrent_worker):
                        store.approve_plan(rows=rows)
                        st = store.wait_for(
                            lambda s: s.get("comp_result") is not None and s["run_state"] in ("Done", "Needs attention", "Error"),
                            timeout=15.0,
                        )
                    self.assertEqual(st["comp_result"]["overall"], "PASS")
                    self.assertFalse((repo / ".opencode" / "opencode.jsonc").exists())
                    self.assertFalse((repo / ".agent-orch" / "opencode_injections.json").exists())
                finally:
                    store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

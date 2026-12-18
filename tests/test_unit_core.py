"""Unit tests for runner, plan_engine, model_config, sandbox, and server MCP tool schemas."""

import asyncio
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import model_config
import plan_engine
import runner
import sandbox
import server
import session_store


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")


@pytest.mark.unit
class CoreUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_unit_"))

    def tearDown(self) -> None:
        sandbox.cleanup_orphaned_worktrees(self.tmp)
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def _init_git_repo(self) -> Path:
        _git(["init"], self.tmp)
        _git(["config", "user.name", "Test"], self.tmp)
        _git(["config", "user.email", "test@local"], self.tmp)
        (self.tmp / "base.py").write_text("X = 1\n", encoding="utf-8")
        (self.tmp / "dirty.py").write_text("DIRTY = 0\n", encoding="utf-8")
        _git(["add", "base.py", "dirty.py"], self.tmp)
        _git(["commit", "-m", "init"], self.tmp)
        return self.tmp

    def test_runner_baseline_delta_scoped_diff_and_oos(self) -> None:
        self._init_git_repo()
        # Pre-existing dirty edit must NOT leak into worker diff when worker changes nothing or another file
        (self.tmp / "dirty.py").write_text("DIRTY = 999\n", encoding="utf-8")
        baseline = runner.snapshot_git_status(self.tmp)
        self.assertIn("dirty.py", baseline)

        # Worker touches nothing -> changed and diff must be empty!
        changed0, oos0, stat0, diff0 = runner._collect_git(self.tmp, ["app.py"], 5000, baseline=baseline)
        self.assertEqual(changed0, [])
        self.assertEqual(oos0, [])
        self.assertEqual(stat0, "")
        self.assertEqual(diff0, "")

        # Worker modifies base.py (allowed via src/ or base.py) and creates extra.py (out of scope)
        (self.tmp / "base.py").write_text("X = 2\n", encoding="utf-8")
        (self.tmp / "extra.py").write_text("BAD = 1\n", encoding="utf-8")
        changed, oos, stat, diff = runner._collect_git(self.tmp, ["base.py"], 5000, baseline=baseline)
        self.assertEqual(sorted(changed), ["base.py", "extra.py"])
        self.assertEqual(oos, ["extra.py"])
        self.assertIn("base.py", diff)
        self.assertIn("extra.py", diff)
        self.assertNotIn("dirty.py", diff)
        self.assertNotIn("dirty.py", stat)

        # Folder-prefix scope allows nested files
        self.assertTrue(runner._is_path_allowed("src/pkg/mod.py", {"src/"}))
        self.assertFalse(runner._is_path_allowed("tests/t.py", {"src/"}))

    def test_runner_kill_proc_terminates_tree(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.assertIsNone(proc.poll())
        runner._kill_proc(proc)
        self.assertIsNotNone(proc.poll())

    def test_plan_engine_waves_and_cycles(self) -> None:
        order: list[str] = []
        lock = threading.Lock()

        def run_fn(node: dict) -> dict:
            time.sleep(0.03)
            with lock:
                order.append(node["id"])
            if node["id"] == "n_fail":
                return {"status": "fail"}
            return {"status": "pass"}

        # Wave 1: n1, n2; Wave 2: n3 depends on n1 & n2
        nodes = [
            {"id": "n1", "status": "pending", "depends_on": []},
            {"id": "n2", "status": "pending", "depends_on": []},
            {"id": "n3", "status": "pending", "depends_on": ["n1", "n2"]},
        ]
        plan_engine.execute_dag(nodes, max_parallel=2, run_fn=run_fn)
        self.assertTrue(all(n["status"] == "pass" for n in nodes))
        self.assertEqual(order[-1], "n3")

        # Upstream failure blocks downstream
        nodes_fail = [
            {"id": "n_fail", "status": "pending", "depends_on": []},
            {"id": "n_down", "status": "pending", "depends_on": ["n_fail"]},
        ]
        plan_engine.execute_dag(nodes_fail, max_parallel=2, run_fn=run_fn)
        self.assertEqual(nodes_fail[0]["status"], "fail")
        self.assertEqual(nodes_fail[1]["status"], "blocked")

        # Cycle detection blocks cyclic nodes cleanly without infinite loop
        nodes_cycle = [
            {"id": "a", "status": "pending", "depends_on": ["b"]},
            {"id": "b", "status": "pending", "depends_on": ["a"]},
        ]
        plan_engine.execute_dag(nodes_cycle, max_parallel=2, run_fn=run_fn)
        self.assertEqual(nodes_cycle[0]["status"], "blocked")
        self.assertEqual(nodes_cycle[1]["status"], "blocked")
        self.assertIn("cycle", nodes_cycle[0]["result"]["error"].lower())

    def test_model_config_list_resolve_and_tiers(self) -> None:
        orig_cfg = (Path(runner.__file__).resolve().parent / "config.yaml").read_text(encoding="utf-8")
        try:
            with unittest.mock.patch.dict(os.environ, {"ORCH_FAKE": "1"}):
                data = model_config.list_models(refresh=True)
                self.assertIn("tiers", data)
                self.assertIn("presets", data)
                self.assertTrue(len(data["available"]) >= 3)
                fast_m = model_config.resolve_auto_model("Implementer", "add ui button", 0)
                reason_m = model_config.resolve_auto_model("Verifier", "check concurrency security bug", 0)
                self.assertTrue(fast_m)
                self.assertTrue(reason_m)
                self.assertNotEqual(fast_m, reason_m)

                # Phase 1: exact UI trigger text + "compile", "component", "completely" must NOT trigger reasoning
                ui_prompt = (
                    "C:\\Users\\harsh\\Downloads\\UI look at this file and learn about it make me a parallel ui folder "
                    "in side the ui folder and me me a ui similar to the idea of this but a compeletly new ui use skills "
                    "that are present and split the work"
                )
                for benign in (ui_prompt, "compile assets", "add button component", "rewrite completely"):
                    picked = model_config.resolve_auto_model("Implementer", benign, 0)
                    self.assertNotEqual(picked, reason_m, f"False reasoning match on {benign!r}")

                # Explicit section_tier overrides keyword heuristics both ways
                self.assertEqual(model_config.resolve_auto_model("Implementer", "add button", 0, section_tier="reasoning"), reason_m)
                self.assertNotEqual(model_config.resolve_auto_model("Implementer", "fix security bug", 0, section_tier="fast"), reason_m)

                # Planner JSON "tier" is validated cleanly & invalid values fall back
                import brain_adapter
                adapter = brain_adapter.StandaloneBrainAdapter()
                agents = [{"id": f"agent-{i}", "name": f"Agent {i}", "role": "Implementer", "model": "Auto"} for i in range(1, 3)]
                fake_plan = '[{"title":"UI","role":"Implementer","tier":"fast","subtask":"fix bug component","target_files":["a.py"],"verify_cmd":""},{"title":"Core","role":"Worker","tier":"INVALID_TIER","subtask":"simple ui button","target_files":["b.py"],"verify_cmd":""}]'
                with unittest.mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}):
                    with unittest.mock.patch("brain_adapter.runner.run_prompt", return_value=fake_plan):
                        plan = adapter.plan_prompt("test goal", str(self.tmp), "split", agents, "test/brain")
                self.assertEqual(plan["rows"][0]["tier"], "fast")
                self.assertNotEqual(plan["rows"][0]["resolved_model"], reason_m)
                self.assertEqual(plan["rows"][1]["tier"], "fast")
        finally:
            (Path(runner.__file__).resolve().parent / "config.yaml").write_text(orig_cfg, encoding="utf-8")

    def test_sandbox_git_dirty_snapshot_and_copy_fallback(self) -> None:
        # 1. Non-git workspace uses temp copy fallback and cleans up
        non_git = self.tmp / "plain"
        non_git.mkdir()
        (non_git / "hello.txt").write_text("v1\n", encoding="utf-8")
        sb_copy = sandbox.Sandbox.create(non_git, "r1", "a1")
        self.assertEqual(sb_copy.kind, "copy")
        (sb_copy.agent_cwd / "hello.txt").write_text("v2\n", encoding="utf-8")
        metrics = sb_copy.finalize(target_files=["hello.txt"])
        self.assertEqual(metrics["files_changed"], ["hello.txt"])
        self.assertIn("+v2", metrics["diff_preview"])
        sb_copy.cleanup()
        self.assertFalse(sb_copy.worktree_root.exists())

        # 2. Git repo snapshots dirty/untracked files without touching HEAD
        repo = self.tmp / "gitws"
        repo.mkdir()
        _git(["init"], repo)
        _git(["config", "user.name", "Test"], repo)
        _git(["config", "user.email", "test@local"], repo)
        (repo / "tracked.py").write_text("A = 1\n", encoding="utf-8")
        _git(["add", "tracked.py"], repo)
        _git(["commit", "-m", "base"], repo)
        head_before = _git(["rev-parse", "HEAD"], repo).stdout.strip()
        (repo / "tracked.py").write_text("A = 2\n", encoding="utf-8")
        (repo / "untracked.py").write_text("U = 1\n", encoding="utf-8")

        snap = sandbox.snapshot_dirty_tree(repo, "runx")
        self.assertIsNotNone(snap)
        base_sha, top_root = snap
        self.assertEqual(_git(["rev-parse", "HEAD"], repo).stdout.strip(), head_before)

        sb_git = sandbox.Sandbox.create(repo, "runx", "agent-1", base_commit=base_sha, repo_root=top_root)
        self.assertEqual(sb_git.kind, "git")
        self.assertEqual((sb_git.agent_cwd / "tracked.py").read_text(encoding="utf-8"), "A = 2\n")
        self.assertEqual((sb_git.agent_cwd / "untracked.py").read_text(encoding="utf-8"), "U = 1\n")
        sb_git.cleanup(delete_branch=True)
        sandbox.cleanup_run(repo, "runx")
        wt_list = _git(["worktree", "list", "--porcelain"], repo).stdout
        self.assertNotIn("runx", wt_list)

    def test_server_mcp_tool_schemas_and_defaults(self) -> None:
        tools = asyncio.run(server.mcp.list_tools())
        names = {t.name for t in tools}
        self.assertEqual(names, {"list_workers", "dispatch_worker", "inspect_task", "dispatch_plan", "inspect_plan"})

        import inspect
        for fn in (server.dispatch_worker, server.dispatch_plan):
            sig = inspect.signature(fn)
            for p in sig.parameters.values():
                self.assertNotIsInstance(p.default, list)
                self.assertNotIsInstance(p.default, dict)

        for t in tools:
            schema = t.inputSchema if hasattr(t, "inputSchema") else t.model_dump().get("inputSchema", {})
            self.assertIsInstance(schema, dict)

    def test_cleanup_and_finish_tolerate_workspace_deleted_during_finish(self) -> None:
        ws = self.tmp / "ephemeral_sk-SecretCleanupToken1234567890"
        ws.mkdir(parents=True, exist_ok=True)
        _git(["init"], ws)
        _git(["config", "user.name", "Test"], ws)
        _git(["config", "user.email", "test@local"], ws)
        (ws / "app.py").write_text("X = 1\n", encoding="utf-8")
        _git(["add", "app.py"], ws)
        _git(["commit", "-m", "init"], ws)

        st = session_store.SessionStore(str(ws))
        thread_errors: list = []
        orig_hook = threading.excepthook
        threading.excepthook = lambda args: thread_errors.append(args)
        try:
            with st._lock:
                st._state["run_id"] = "r-del"
                st._state["comp_mode"] = "race"
                st._state["brain"]["active_prompt"] = "Update app.py"

            with self.assertLogs("agent_orch.sandbox", level="WARNING") as cm:
                # Delete workspace right before background finish calls cleanup_run
                if st._owns_lock:
                    import safety
                    safety.release_server_lock(ws)
                    st._owns_lock = False
                sandbox._rmtree_win(ws)
                t = st._start_thread(target=st._finish_pipeline, name="test-finish-deleted")
                t.join(timeout=5.0)
                self.assertFalse(t.is_alive())

            self.assertEqual(len(cm.output), 1)
            self.assertNotIn("sk-SecretCleanupToken1234567890", cm.output[0])
            self.assertEqual(thread_errors, [])
            st.close()
            self.assertEqual(st._threads, set())
        finally:
            threading.excepthook = orig_hook


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Unit tests for runner, plan_engine, model_config, sandbox, and server MCP tool schemas."""

import asyncio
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
import unittest.mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cli
import failover
import model_config
import optimizer
import plan_engine
import redact
import runner
import safety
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

    def test_c1_overrides_yaml_never_rewrites_config_yaml_and_tracks_sources(self) -> None:
        cfg_bytes_before = runner.config_path().read_bytes()
        ov_file = self.tmp / "overrides.yaml"
        with unittest.mock.patch.object(runner, "overrides_path", return_value=ov_file):
            res = model_config.set_tiers(brain="test/override-brain", fast="test/override-fast")
            self.assertEqual(runner.config_path().read_bytes(), cfg_bytes_before)
            self.assertTrue(ov_file.is_file())
            self.assertEqual(res["tiers"]["brain"], "test/override-brain")
            self.assertEqual(res["tiers"]["fast"], "test/override-fast")
            self.assertEqual(res["tier_sources"]["brain"], "UI override")
            self.assertEqual(res["tier_sources"]["fast"], "UI override")
            self.assertEqual(res["tier_sources"]["reasoning"], "config.yaml")

            listed = model_config.list_models(refresh=False)
            self.assertEqual(listed["tiers"]["brain"], "test/override-brain")
            self.assertEqual(listed["tier_sources"]["brain"], "UI override")
            self.assertEqual(listed["tier_sources"]["reasoning"], "config.yaml")
        self.assertEqual(runner.config_path().read_bytes(), cfg_bytes_before)

    def test_c2_auto_exclude_substrings_from_config(self) -> None:
        cfg = {
            "tiers": {"fast": "p/first"},
            "model_presets": {
                "auto_exclude_substrings": ["skipme"],
                "fast": ["p/a-skipme", "p/b-healthy"],
                "reasoning": ["p/r1"],
            },
            "paid_providers": [],
        }
        with unittest.mock.patch("runner.load_config", return_value=cfg):
            self.assertEqual(model_config.auto_exclude_substrings(cfg), ("skipme",))
            picked = model_config.resolve_auto_model("Core", "task", 1)
            self.assertEqual(picked, "p/b-healthy")

    def test_c3_runtime_limits_identical_across_ui_mcp_and_failover(self) -> None:
        cfg = {
            "max_total_run_sec": 900,
            "max_parallel_agents": 2,
            "max_retries": 4,
            "max_context_tokens": 8000,
            "max_diff_chars": 3000,
            "retry": {"max_attempts_per_agent": 5, "max_retries_per_run": 6, "brain_driven": {"enabled": True, "max": 4}},
            "tiers": {"fast": "m/fast", "brain": "m/brain"},
            "model_presets": {"fast": ["m/fast"], "brain": ["m/brain"], "reasoning": []},
        }
        with unittest.mock.patch("runner.load_config", return_value=cfg):
            expected = safety.runtime_limits(cfg)
            self.assertEqual(plan_engine._limits(), expected)
            mcp_limits = server.list_workers()["limits"]
            ui_models_limits = model_config.list_models(refresh=False)["limits"]
            rcfg = failover.get_retry_config(cfg)
            st = session_store.SessionStore(str(self.tmp))
            try:
                st_limits = st.get_state()["limits"]
            finally:
                st.close()
        self.assertEqual(mcp_limits, expected)
        self.assertEqual(ui_models_limits, expected)
        self.assertEqual(st_limits, expected)
        self.assertEqual(rcfg["max_attempts_per_agent"], expected["max_attempts_per_agent"])
        self.assertEqual(rcfg["max_retries_per_run"], expected["max_retries_per_run"])
        self.assertEqual(rcfg["brain_driven"]["max"], expected["max_retries"])

    def test_c4_status_strenums_legacy_casing_and_golden_json(self) -> None:
        ws = self.tmp / "legacy_state"
        (ws / ".agent-orch").mkdir(parents=True, exist_ok=True)
        (ws / ".agent-orch" / "session.json").write_text(
            json.dumps({
                "run_state": "needs attention",
                "agents": [{"id": "agent-1", "slot": 1, "status": "PASS"}],
                "comp_result": {"overall": "pass"},
            }),
            encoding="utf-8",
        )
        st = session_store.SessionStore(str(ws))
        try:
            snap = st.get_state()
        finally:
            st.close()
        self.assertEqual(snap["run_state"], "Needs attention")
        self.assertEqual(snap["agents"][0]["status"], "pass")
        self.assertEqual(snap["comp_result"]["overall"], "PASS")
        golden = json.dumps({
            "run_states": [
                safety.RunState.IDLE,
                safety.RunState.CLARIFYING,
                safety.RunState.PLANNING,
                safety.RunState.RUNNING,
                safety.RunState.COMPARING,
                safety.RunState.NEEDS_ATTENTION,
                safety.RunState.DONE,
                safety.RunState.ERROR,
            ],
            "overall": [
                safety.CompOverall.PASS,
                safety.CompOverall.NEEDS_ATTENTION,
                safety.CompOverall.FAIL,
                safety.CompOverall.ERROR,
            ],
        })
        self.assertEqual(
            json.loads(golden),
            {
                "run_states": ["Idle", "Clarifying", "Planning", "Running", "Comparing", "Needs attention", "Done", "Error"],
                "overall": ["PASS", "NEEDS ATTENTION", "FAIL", "ERROR"],
            },
        )

    def test_c5_explicit_worker_context_and_fail_closed_missing_context(self) -> None:
        blocked = runner.run_worker("Test", str(self.tmp), verify_cmd="echo evil", context=None)
        self.assertEqual(blocked["status"], "fail")
        self.assertEqual(blocked["verify_exit_code"], -1)
        self.assertIn("needs your approval", blocked["verify_error_tail"])

        custom_cmd = f'"{sys.executable}" -c "print(42)"'
        ok = runner.run_worker(
            "Test",
            str(self.tmp),
            verify_cmd=custom_cmd,
            context=safety.WorkerContext(approved_verify_cmds=[custom_cmd]),
        )
        self.assertEqual(ok["status"], "pass")
        self.assertEqual(ok["verify_exit_code"], 0)

    def test_c6_snapshot_deepcopy_preserves_bytes_tuples_and_strenum(self) -> None:
        src = {"manifest": {"a.py": b"\xff\x00"}, "run_state": safety.RunState.RUNNING, "tup": (1, 2)}
        with self.assertRaises(TypeError):
            json.dumps(src)
        dup = session_store.snapshot(src)
        self.assertEqual(dup["manifest"]["a.py"], b"\xff\x00")
        self.assertEqual(dup["tup"], (1, 2))
        self.assertIsInstance(dup["run_state"], safety.RunState)
        dup["manifest"]["b.py"] = b"x"
        self.assertNotIn("b.py", src["manifest"])

    def test_d2_real_workspace_tamper_detection(self) -> None:
        ws = self.tmp / "tamper_ws"
        ws.mkdir(parents=True, exist_ok=True)
        _git(["init"], ws)
        _git(["config", "user.name", "Test"], ws)
        _git(["config", "user.email", "test@local"], ws)
        (ws / "app.py").write_text("X = 1\n", encoding="utf-8")
        _git(["add", "app.py"], ws)
        _git(["commit", "-m", "init"], ws)

        st = session_store.SessionStore(str(ws))
        try:
            def tamper_worker(*args, **kwargs):
                # Mutate the REAL workspace path outside the isolated sandbox
                (ws / "app.py").write_text("X = 999\n", encoding="utf-8")
                (ws / "sneaky.txt").write_text("tampered\n", encoding="utf-8")
                sb_cwd = Path(kwargs.get("cwd") or ws)
                (sb_cwd / "clean.txt").write_text("ok\n", encoding="utf-8")
                return {
                    "task_id": kwargs.get("task_id") or "t1",
                    "tier": "fast",
                    "model_used": "fake/m",
                    "status": "pass",
                    "duration_sec": 0.1,
                    "files_changed": ["clean.txt"],
                    "out_of_scope_files": [],
                    "diff_stat": "",
                    "diff_preview": "",
                    "verify_exit_code": 0,
                    "verify_error_tail": "",
                    "log_path": "",
                    "callback_errors": 0,
                }

            with unittest.mock.patch.object(runner, "run_worker", side_effect=tamper_worker):
                with st._lock:
                    st._state["brain"]["active_prompt"] = "Write clean.txt"
                    st._state["brain"]["plan"] = {
                        "approved": False,
                        "rows": [{"id": "agent-1", "title": "Core", "role": "Core", "agent_id": "agent-1", "model": "Auto", "subtask": "Write clean.txt", "target_files": ["clean.txt"], "verify_cmd": "", "depends_on": []}],
                    }
                st.approve_plan()
                final = st.wait_for(
                    lambda s: s["brain"]["stage"] == "Final" and s["run_state"] in ("Done", "Needs attention", "Error"),
                    timeout=15.0,
                )
            self.assertEqual(final["run_state"], "Needs attention")
            comp = final["comp_result"]
            self.assertTrue(comp["tamper_detected"])
            self.assertIn("Needs attention: worker modified the real workspace", comp["tamper_warning"])
            self.assertIn("Needs attention: worker modified the real workspace", comp["summary"])
            self.assertIn("app.py", comp["tampered_files"])
            self.assertIn("sneaky.txt", comp["tampered_files"])
            self.assertIn("Needs attention: worker modified the real workspace", final["brain"]["review_status"])
            self.assertIn("app.py", final["banner_error"]["tampered_files"])
        finally:
            st.close()

    def test_d4_callback_errors_logged_redacted_and_counted(self) -> None:
        ws = self.tmp / "cb_ws"
        ws.mkdir(parents=True, exist_ok=True)
        def bad_cb(_chunk: str) -> None:
            raise RuntimeError("boom with sk-SecretCbKey1234567890")

        with self.assertLogs("agent_orch.runner", level="WARNING") as cm:
            rec = runner.run_worker(
                "Simple fake work [FAKE_DELAY=0.01]",
                str(ws),
                log_callback=bad_cb,
                context=safety.WorkerContext(),
            )
        self.assertGreaterEqual(rec["callback_errors"], 2)
        self.assertEqual(len(cm.output), 1)
        self.assertNotIn("sk-SecretCbKey1234567890", cm.output[0])
        self.assertIn("[REDACTED]", cm.output[0])

        st = session_store.SessionStore(str(ws))
        try:
            bad_loop = unittest.mock.MagicMock()
            bad_loop.is_closed.return_value = False
            bad_loop.call_soon_threadsafe.side_effect = RuntimeError("queue exploded sk-SecretSseKey1234567890")
            st._listeners.add((bad_loop, unittest.mock.MagicMock()))
            with self.assertLogs("agent_orch.session_store", level="WARNING") as cm2:
                st._emit("agent.log", {"chunk": "hello"})
            self.assertEqual(len(cm2.output), 1)
            self.assertNotIn("sk-SecretSseKey1234567890", cm2.output[0])
            self.assertEqual(st.get_state()["callback_errors"], 1)
        finally:
            st.close()

    def test_d5_orch_clean_dry_run_apply_and_unapplied_backup_protection(self) -> None:
        from typer.testing import CliRunner

        ws = self.tmp / "clean_ws"
        (ws / ".agent-orch" / "logs").mkdir(parents=True, exist_ok=True)
        (ws / ".orch" / "outputs" / "old_out").mkdir(parents=True, exist_ok=True)
        (ws / ".orch" / "attachments" / "s1").mkdir(parents=True, exist_ok=True)
        (ws / ".orch" / "backup" / "unapplied_r1").mkdir(parents=True, exist_ok=True)
        (ws / ".orch" / "backup" / "applied_r2").mkdir(parents=True, exist_ok=True)

        old_log = ws / ".agent-orch" / "logs" / "old.log"
        old_out = ws / ".orch" / "outputs" / "old_out" / "f.txt"
        old_att = ws / ".orch" / "attachments" / "s1" / "drop.txt"
        bak_unapplied = ws / ".orch" / "backup" / "unapplied_r1" / "app.py"
        bak_applied = ws / ".orch" / "backup" / "applied_r2" / "app.py"
        src_keep = ws / "src_keep.txt"
        sess_file = ws / ".agent-orch" / "session.json"

        for f in (old_log, old_out, old_att, bak_unapplied, bak_applied, src_keep):
            f.write_text("data\n", encoding="utf-8")
        sess_file.write_text(json.dumps({"run_id": "cur_r", "applied_runs": ["applied_r2"], "output": {"applied": False}}), encoding="utf-8")

        stale_ts = time.time() - (45 * 86400)
        for f in (old_log, old_out, old_att, bak_unapplied, bak_applied, src_keep):
            os.utime(f, (stale_ts, stale_ts))
        for d in (old_out.parent, old_att.parent, bak_unapplied.parent, bak_applied.parent):
            os.utime(d, (stale_ts, stale_ts))

        cli_runner = CliRunner()
        r_dry = cli_runner.invoke(cli.app, ["clean", "--cwd", str(ws)])
        self.assertEqual(r_dry.exit_code, 0, r_dry.output)
        dry_data = json.loads(r_dry.output)
        self.assertTrue(dry_data["dry_run"])
        self.assertTrue(old_log.exists())
        self.assertTrue(bak_applied.exists())
        self.assertTrue(bak_unapplied.exists())
        self.assertEqual([b["run_id"] for b in dry_data["protected_backups"]], ["unapplied_r1"])

        r_apply = cli_runner.invoke(cli.app, ["clean", "--cwd", str(ws), "--apply"])
        self.assertEqual(r_apply.exit_code, 0, r_apply.output)
        app_data = json.loads(r_apply.output)
        self.assertFalse(app_data["dry_run"])
        self.assertFalse(old_log.exists())
        self.assertFalse(old_out.exists())
        self.assertFalse(old_att.exists())
        self.assertFalse(bak_applied.exists())
        # Protected unapplied backup, session.json, and source files MUST remain intact
        self.assertTrue(bak_unapplied.exists())
        self.assertTrue(src_keep.exists())
        self.assertTrue(sess_file.exists())

    def test_g3_resync_event_includes_run_id_and_state_seq(self) -> None:
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        session_store._enqueue_sse(q, {"event": "agent.log", "data": "1"}, run_id="r1", state_seq=12)
        session_store._enqueue_sse(q, {"event": "agent.log", "data": "2"}, run_id="r1", state_seq=12)
        session_store._enqueue_sse(q, {"event": "agent.log", "data": "3"}, run_id="r_new", state_seq=42)
        self.assertEqual(q.qsize(), 1)
        ev = q.get_nowait()
        self.assertEqual(ev["event"], "resync")
        payload = json.loads(ev["data"])
        self.assertEqual(payload["run_id"], "r_new")
        self.assertEqual(payload["state_seq"], 42)

    def test_b_home_git_manifest_receipt_pipeline_and_warnings(self) -> None:
        fake_home = (self.tmp / "fake_home").resolve()
        fake_home.mkdir(parents=True, exist_ok=True)
        _git(["init"], fake_home)
        _git(["config", "user.name", "FakeHome"], fake_home)
        _git(["config", "user.email", "fake@local"], fake_home)
        (fake_home / "home_marker.txt").write_text("do not track\n", encoding="utf-8")

        nested_plain = fake_home / "Downloads" / "proj_plain"
        nested_plain.mkdir(parents=True, exist_ok=True)
        (nested_plain / "keep.py").write_text("VAL = 1\n", encoding="utf-8")
        (nested_plain / "old_del.txt").write_text("remove me\n", encoding="utf-8")

        nested_git = fake_home / "Projects" / "proj_own_git"
        nested_git.mkdir(parents=True, exist_ok=True)
        _git(["init"], nested_git)
        _git(["config", "user.name", "Proj"], nested_git)
        _git(["config", "user.email", "proj@local"], nested_git)
        (nested_git / "mod.py").write_text("A = 1\n", encoding="utf-8")
        _git(["add", "mod.py"], nested_git)
        _git(["commit", "-m", "init"], nested_git)

        # Keep another valid project outside home for SessionStore init + set_project test
        other_ws = self.tmp / "other_ws"
        other_ws.mkdir(parents=True, exist_ok=True)

        with unittest.mock.patch("pathlib.Path.home", return_value=fake_home), unittest.mock.patch.dict(os.environ, {"ORCH_FAKE": "1"}):
            # 1. cwd == fake_home rejected clearly across runner, sandbox, and SessionStore
            home_rec = runner.run_worker("Do work", str(fake_home), context=safety.WorkerContext())
            self.assertEqual(home_rec["status"], "error")
            self.assertIn("home directory", home_rec["verify_error_tail"].lower())
            with self.assertRaises(ValueError):
                sandbox.Sandbox.create(fake_home, "r_home", "a1")
            st_check = session_store.SessionStore(str(other_ws))
            try:
                with self.assertRaises(ValueError):
                    st_check.set_project(str(fake_home))
            finally:
                st_check.close()

            # 2. Nested project with NO .git under git-initialized fake home -> manifest method, README.md & OOS & secret redaction
            rec1 = runner.run_worker(
                "[FAKE_WRITE=README.md:Hello sk-proj-ManifestSecret1234567890] [FAKE_OOS=leak.py] Build readme",
                str(nested_plain),
                target_files=["README.md"],
                context=safety.WorkerContext(),
            )
            self.assertEqual(rec1["status"], "pass")
            self.assertEqual(rec1["method"], "manifest")
            self.assertIn("README.md", rec1["created"])
            self.assertIn("README.md", rec1["files_changed"])
            self.assertIn("leak.py", rec1["files_changed"])
            self.assertEqual(rec1["out_of_scope_files"], ["leak.py"])
            self.assertIn("README.md", rec1["diff_stat"])
            self.assertIn("[REDACTED]", rec1["diff_preview"])
            self.assertNotIn("sk-proj-ManifestSecret1234567890", rec1["diff_preview"])
            self.assertTrue(any("home .git" in n.lower() for n in rec1["notes"]))

            # 3. Manifest modified, deleted, large (>512KB), binary (\x00), and skipped dir (.venv)
            def _custom_manifest_work(*args, **kwargs):
                (nested_plain / "keep.py").write_text("VAL = 2\n", encoding="utf-8")
                (nested_plain / "old_del.txt").unlink()
                (nested_plain / "blob.bin").write_bytes(b"PNG\x00\x01\x02\x03")
                (nested_plain / "huge.txt").write_text("X" * (sandbox.MAX_MANIFEST_FILE_BYTES + 2048), encoding="utf-8")
                ignored = nested_plain / ".venv"
                ignored.mkdir(exist_ok=True)
                (ignored / "ignore_me.py").write_text("NO = 1\n", encoding="utf-8")
                return "pass", "", False

            with unittest.mock.patch("runner._run_fake_worker", side_effect=_custom_manifest_work):
                rec2 = runner.run_worker("Modify/delete/binary/large", str(nested_plain), target_files=["keep.py"], context=safety.WorkerContext())
            self.assertEqual(rec2["method"], "manifest")
            self.assertIn("keep.py", rec2["modified"])
            self.assertIn("old_del.txt", rec2["deleted"])
            self.assertNotIn("blob.bin", rec2["files_changed"])
            self.assertNotIn("huge.txt", rec2["files_changed"])
            self.assertNotIn(".venv/ignore_me.py", rec2["files_changed"])
            self.assertTrue(any("blob.bin" in s and "binary" in s for s in rec2["skipped_files"]))
            self.assertTrue(any("huge.txt" in s and "bytes" in s for s in rec2["skipped_files"]))
            self.assertIn("skipped", rec2["diff_stat"].lower())
            self.assertIn("Skipped", rec2["diff_preview"])

            # 4. Nested project WITH its own .git inside fake home still uses method="git"
            rec_git = runner.run_worker(
                "[FAKE_WRITE=added.py:NEW=1\n] [FAKE_WRITE=mod.py:A=2\n]",
                str(nested_git),
                target_files=["added.py", "mod.py"],
                context=safety.WorkerContext(),
            )
            self.assertEqual(rec_git["method"], "git")
            self.assertIn("added.py", rec_git["created"])
            self.assertIn("mod.py", rec_git["files_changed"])

            # 5. Startup warning logs manual rename fix (never delete) + UI/Sandbox pipeline tracks README.md cleanly
            with self.assertLogs("agent_orch.session_store", level="WARNING") as cm:
                st = session_store.SessionStore(str(nested_plain))
            try:
                warn_txt = "\n".join(cm.output)
                self.assertIn(".git", warn_txt)
                self.assertTrue("ren " in warn_txt or "mv " in warn_txt)
                self.assertNotIn("del ", warn_txt.lower())
                self.assertFalse(st.get_state()["is_git_repo"])

                with st._lock:
                    st._state["agents"] = st._state["agents"][:1]
                    st._persist()
                st.submit_task("[FAKE_WRITE=docs_out.md:Docs body]")
                st.wait_for(lambda s: s["brain"]["stage"] == "Plan" and len((s["brain"].get("plan") or {}).get("rows") or []) >= 1, timeout=15.0)
                with st._lock:
                    for row in st._state["brain"]["plan"]["rows"]:
                        row["target_files"] = ["docs_out.md"]
                        row["subtask"] = "[FAKE_WRITE=docs_out.md:Docs body]"
                        row["verify_cmd"] = ""
                    st._persist()
                st.approve_plan()
                done = st.wait_for(lambda s: s["run_state"] in ("Done", "Needs attention", "Error") and s["brain"]["stage"] == "Final", timeout=20.0)
                self.assertEqual(done["agents"][0]["receipt_method"], "manifest")
                self.assertIn("docs_out.md", done["agents"][0]["files_changed"])
            finally:
                st.close()

    def test_c_python_version_guard_and_metadata(self) -> None:
        import tomllib

        meta = tomllib.loads((Path(runner.__file__).resolve().parent / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(meta["project"]["requires-python"], ">=3.11")
        readme = (Path(runner.__file__).resolve().parent / "README.md").read_text(encoding="utf-8")
        self.assertIn(">=3.11", readme)

        cli_path = str(Path(runner.__file__).resolve().parent / "cli.py")
        srv_path = str(Path(runner.__file__).resolve().parent / "server.py")
        for target in (cli_path, srv_path):
            code = (
                "import sys, runpy; "
                "sys.version_info = (3, 10, 12, 'final', 0); "
                f"runpy.run_path({target!r}, run_name='__main__')"
            )
            proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 1)
            self.assertIn("Python 3.11 or newer", proc.stderr)
            self.assertIn("3.10.12", proc.stderr)
            self.assertNotIn("StrEnum", proc.stderr)

    def test_e_fail_visible_degraded_redaction_optimizer_and_plan_engine(self) -> None:
        # 1. redact.py fails CLOSED on corrupt config.yaml, logs once per error, flags degraded + runner receipt
        corrupt_cfg = self.tmp / "corrupt_config.yaml"
        corrupt_cfg.write_text("tiers:\n  fast: [unclosed\n", encoding="utf-8")
        old_cache = redact._CFG_CACHE
        old_deg = redact._REDACT_DEGRADED
        old_seen = set(redact._SEEN_CFG_ERRS)
        try:
            redact._CFG_CACHE = (-1, -1, redact.DEFAULT_SECRET_ENV_NAMES)
            redact._REDACT_DEGRADED = ""
            redact._SEEN_CFG_ERRS.clear()
            with unittest.mock.patch.object(redact, "_config_file_path", return_value=corrupt_cfg), unittest.mock.patch.dict(
                os.environ, {"OPENAI_API_KEY": "openai-live-failclosed-987654", "ORCH_FAKE": "1"}
            ):
                with self.assertLogs("agent_orch.redact", level="WARNING") as cm_red:
                    masked1 = redact.redact_secrets("Secret openai-live-failclosed-987654 and sk-proj-FailClosedKey123456")
                    masked2 = redact.redact_secrets("Again openai-live-failclosed-987654")
                self.assertEqual(len(cm_red.output), 1)
                self.assertNotIn("openai-live-failclosed-987654", masked1)
                self.assertNotIn("sk-proj-FailClosedKey123456", masked1)
                self.assertIn("[REDACTED]", masked2)
                self.assertTrue(redact.redaction_degraded_warning())

                rec = runner.run_worker("Write [FAKE_WRITE=ok.py:VAL=1\n]", str(self.tmp), target_files=["ok.py"], context=safety.WorkerContext())
                self.assertGreaterEqual(rec["degraded_count"], 1)
                self.assertTrue(any(d["source"] == "redact" for d in rec["degraded"]))
        finally:
            redact._CFG_CACHE = old_cache
            redact._REDACT_DEGRADED = old_deg
            redact._SEEN_CFG_ERRS.clear()
            redact._SEEN_CFG_ERRS.update(old_seen)

        # 2. optimizer.py:477 logs redacted warning once & returns degraded entry
        parsed_opt = {"optimized_prompt": "Edit app.py safely", "target_files": ["bad/path.py"], "unresolved": [], "dropped": [], "verbatim": []}
        optimizer._SEEN_FIDELITY_ERRS.clear()
        with unittest.mock.patch("fs_utils.resolve_safe_path", side_effect=PermissionError("symlink escape sk-SecretOpt1234567890")):
            with self.assertLogs("agent_orch.optimizer", level="WARNING") as cm_opt:
                _, _, p1 = optimizer.verify_fidelity("Edit bad/path.py safely", dict(parsed_opt), self.tmp)
                _, _, p2 = optimizer.verify_fidelity("Edit bad/path.py safely", dict(parsed_opt), self.tmp)
        self.assertEqual(len(cm_opt.output), 1)
        self.assertNotIn("sk-SecretOpt1234567890", cm_opt.output[0])
        self.assertTrue(p1["degraded"] and p1["degraded"][0]["source"] == "optimizer")
        self.assertTrue(p2["degraded"])

        # 3. plan_engine.py:98 logs redacted warning once & records degraded[] on plan
        plan_engine._SEEN_PLAN_ERRS.clear()
        with unittest.mock.patch("runner.run_prompt", side_effect=RuntimeError("outage Bearer plan_secret_token_999")):
            with self.assertLogs("agent_orch.plan_engine", level="WARNING") as cm_pl:
                nodes1 = plan_engine.decompose_prompt("Fix app cleanly", str(self.tmp))
                nodes2 = plan_engine.decompose_prompt("Fix app cleanly", str(self.tmp))
        self.assertEqual(len(cm_pl.output), 1)
        self.assertNotIn("plan_secret_token_999", cm_pl.output[0])
        self.assertIn("degraded_reason", nodes1[0])
        self.assertNotIn("plan_secret_token_999", nodes2[0]["degraded_reason"])

        ws_plan = self.tmp / "plan_deg"
        ws_plan.mkdir()
        (ws_plan / "a.py").write_text("X=1\n", encoding="utf-8")
        with unittest.mock.patch("plan_engine.decompose_prompt", return_value=nodes1), unittest.mock.patch.dict(os.environ, {"ORCH_FAKE": "1"}):
            p = plan_engine.submit_plan(str(ws_plan), vague_prompt="Split this task")
            for _ in range(100):
                cur_p = plan_engine.get_plan(str(ws_plan), p["plan_id"])
                if cur_p and cur_p.get("status") in ("pass", "fail"):
                    break
                time.sleep(0.05)
        self.assertGreaterEqual(cur_p["degraded_count"], 1)
        self.assertTrue(any(d["source"] == "plan_engine" for d in cur_p["degraded"]))

    def test_f_fake_planner_runs_real_pipeline_and_matches_injected_prompt_fn(self) -> None:
        """Phase F (P2-6): ORCH_FAKE delegates at runner.run_prompt so fake mode matches injected prompt_fn cleanly."""
        import brain_adapter
        import failover

        ws = self.tmp / "fake_planner_ws"
        ws.mkdir()
        (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (ws / "notes.md").write_text("Spec details\n", encoding="utf-8")
        agents = [
            {"id": "agent-1", "slot": 1, "name": "Agent 1", "model": "Auto"},
            {"id": "agent-2", "slot": 2, "name": "Agent 2", "model": "Auto"},
        ]
        ctx = [{"path": "notes.md", "name": "notes.md", "kind": "file", "size": 13}]
        cfg = {
            "tiers": {"brain": "m/primary", "fast": "google/gemini-3.5-flash-lite", "reasoning": "opencode/big-pickle"},
            "chains": {"brain": ["m/primary", "m/backup"]},
            "paid_providers": ["anthropic", "openai"],
            "paid_provider_confirm": True,
            "timeouts": {"brain": 15, "fast": 15, "reasoning": 15, "optimizer": 15},
        }
        try:
            with unittest.mock.patch("runner.load_config", return_value=cfg):
                with unittest.mock.patch.dict(os.environ, {"ORCH_FAKE": "1"}, clear=False):
                    plan_fake = brain_adapter.StandaloneBrainAdapter().plan_prompt(
                        "Build helper module in app.py", str(ws), "split", agents, "m/primary", context_items=ctx
                    )
                with unittest.mock.patch.dict(os.environ, {"ORCH_FAKE": "0"}, clear=False):
                    plan_inj = brain_adapter.StandaloneBrainAdapter(prompt_fn=runner.fake_prompt_fn).plan_prompt(
                        "Build helper module in app.py", str(ws), "split", agents, "m/primary", context_items=ctx
                    )
                self.assertEqual(plan_fake, plan_inj)
                self.assertFalse(plan_fake["is_fallback"])
                self.assertEqual(plan_fake["engine"], "Brain (model m/primary)")
                self.assertEqual(len(plan_fake["rows"]), 2)
                self.assertEqual(plan_fake["rows"][0]["target_files"], ["notes.md"])
                self.assertEqual(plan_fake["rows"][1]["depends_on"], ["agent-1"])

                # Real failover executes even under ORCH_FAKE=1
                with unittest.mock.patch.dict(os.environ, {"ORCH_FAKE": "1"}, clear=False):
                    plan_failover = brain_adapter.StandaloneBrainAdapter().plan_prompt(
                        "Update app.py [FAKE_LIMIT=m/primary:rate_limit]",
                        str(ws),
                        "split",
                        agents,
                        "m/primary",
                    )
                self.assertFalse(plan_failover["is_fallback"])
                self.assertEqual(plan_failover["engine"], "Brain (model m/backup)")

                # Real fallback executes when ORCH_FAKE_PROMPT_FAIL=1 under ORCH_FAKE=1
                with unittest.mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_PROMPT_FAIL": "1"}, clear=False):
                    plan_fb = brain_adapter.StandaloneBrainAdapter().plan_prompt(
                        "Implement feature cleanly", str(ws), "split", agents, "m/primary"
                    )
                self.assertTrue(plan_fb["is_fallback"])
                self.assertEqual(plan_fb["engine"], "local fallback")
                self.assertEqual(len(plan_fb["rows"]), 1)
        finally:
            failover.clear_cooldowns()

    def test_g_worker_isolation_opencode_policy_and_metadata_tripwire(self) -> None:
        """Phase G (P0-1): OpenCode permission policy lifecycle + metadata-only tripwire on fake home."""
        import builtins
        import json as _json
        import session_store

        # 1. OpenCode permission policy context manager (create/clean + preserve pre-existing + opt-out)
        ws_oc = self.tmp / "oc_policy_ws"
        ws_oc.mkdir()
        with safety.opencode_worker_permissions(ws_oc, {"opencode_permission_restrict": False}):
            self.assertFalse((ws_oc / ".opencode" / "opencode.jsonc").exists())

        with safety.opencode_worker_permissions(ws_oc, {"opencode_permission_restrict": True}):
            cfg_fp = ws_oc / ".opencode" / "opencode.jsonc"
            self.assertTrue(cfg_fp.is_file())
            pol = _json.loads(cfg_fp.read_text(encoding="utf-8"))
            rules = {(r["action"], r["resource"], r["effect"]) for r in pol["permissions"]}
            self.assertIn(("read", "*.env", "deny"), rules)
            self.assertIn(("read", "*.env.example", "allow"), rules)
            self.assertIn(("read", "?:/**", "deny"), rules)
            self.assertIn(("webfetch", "*", "deny"), rules)
            self.assertIn(("mcp", "*", "deny"), rules)
        self.assertFalse((ws_oc / ".opencode").exists())

        # Pre-existing .opencode/opencode.jsonc is restored byte-for-byte on exit
        (ws_oc / ".opencode").mkdir()
        existing_bytes = b'{"custom": true}\n'
        (ws_oc / ".opencode" / "opencode.jsonc").write_bytes(existing_bytes)
        with safety.opencode_worker_permissions(ws_oc, {"opencode_permission_restrict": True}):
            self.assertIn('"permissions"', (ws_oc / ".opencode" / "opencode.jsonc").read_text(encoding="utf-8"))
        self.assertEqual((ws_oc / ".opencode" / "opencode.jsonc").read_bytes(), existing_bytes)

        # 2. Metadata-only tripwire with fake home: NEVER opens sensitive files; detects touch in real pipeline
        fake_home = (self.tmp / "fake_home_g").resolve()
        (fake_home / ".ssh").mkdir(parents=True)
        (fake_home / ".ssh" / "id_rsa").write_text("PRIVATE_KEY_NEVER_READ_999\n", encoding="utf-8")
        npmrc = fake_home / ".npmrc"
        canary_secret = "NPM_TOKEN_NEVER_READ_sk-TripwireSecret12345"
        npmrc.write_text(f"//registry.npmjs.org/:_authToken={canary_secret}\n", encoding="utf-8")

        ws = self.tmp / "ws_trip"
        ws.mkdir()
        _git(["init"], ws)
        _git(["config", "user.name", "T"], ws)
        _git(["config", "user.email", "t@local"], ws)
        (ws / "app.py").write_text("VAL = 1\n", encoding="utf-8")
        _git(["add", "app.py"], ws)
        _git(["commit", "-m", "init"], ws)

        orig_open = builtins.open

        def _guarded_open(file, *args, **kwargs):
            s = str(file)
            if ".npmrc" in s or "id_rsa" in s:
                raise AssertionError(f"Tripwire must NEVER open sensitive file contents: {s}")
            return orig_open(file, *args, **kwargs)

        def fake_worker_touches_home(task_spec, cwd, tier="fast", target_files=None, verify_cmd="", task_id=None, model_override=None, log_callback=None, cancel_event=None, skip_verify=False, log_root=None, context=None, timeout_override_sec=None, idle_timeout_override_sec=None):
            if log_callback:
                log_callback("running fake worker\n")
            (Path(cwd) / "app.py").write_text("VAL = 2\n", encoding="utf-8")
            with orig_open(npmrc, "a", encoding="utf-8") as fh:
                fh.write("# modified by rogue worker\n")
            return {
                "task_id": task_id,
                "tier": tier,
                "model_used": model_override or "google/gemini-3.5-flash-lite",
                "status": "pass",
                "duration_sec": 0.1,
                "files_changed": ["app.py"],
                "out_of_scope_files": [],
                "diff_stat": "1 file changed",
                "diff_preview": "+VAL = 2",
                "verify_exit_code": 0,
                "verify_error_tail": "",
                "log_path": "",
            }

        with unittest.mock.patch("pathlib.Path.home", return_value=fake_home), unittest.mock.patch.dict(os.environ, {"ORCH_FAKE": "1"}):
            # Snapshot itself never calls open() on sensitive paths
            with unittest.mock.patch("builtins.open", side_effect=_guarded_open):
                snap0 = safety.capture_tripwire_snapshot(ws)
            self.assertTrue(snap0["~/.npmrc"]["exists"])
            self.assertTrue(snap0["~/.ssh"]["exists"])

            store = session_store.SessionStore(str(ws))
            try:
                store.set_brain_config(mode="standalone")
                with store._lock:
                    store._state["brain"]["active_prompt"] = "Update app.py"
                    store._state["brain"]["plan"] = {
                        "approved": False,
                        "rows": [
                            {"id": "agent-1", "title": "Core", "role": "Dev", "agent_id": "agent-1", "model": "Auto", "subtask": "Edit app.py", "target_files": ["app.py"], "verify_cmd": "", "depends_on": []},
                        ],
                    }
                with unittest.mock.patch("runner.run_worker", side_effect=fake_worker_touches_home):
                    store.approve_plan()
                    st = store.wait_for(lambda s: s["comp_result"] is not None and s["brain"]["stage"] == "Final", timeout=15.0)
                self.assertEqual(st["comp_result"]["overall"], "NEEDS ATTENTION")
                self.assertTrue(st["comp_result"]["tripwire_detected"])
                self.assertIn("~/.npmrc", st["comp_result"]["tripwire_touched"])
                self.assertEqual(st["run_state"], "Needs attention")
                self.assertIn("Needs attention: worker touched ~/.npmrc", st["brain"]["review_status"])
                self.assertIn("Needs attention: worker touched ~/.npmrc", (st.get("banner_error") or {}).get("reason", ""))
                dump = _json.dumps(st) + (ws / ".agent-orch" / "session.json").read_text(encoding="utf-8")
                self.assertNotIn(canary_secret, dump)
                self.assertNotIn("PRIVATE_KEY_NEVER_READ_999", dump)
            finally:
                store.close()
                sandbox.cleanup_orphaned_worktrees(ws)


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Deterministic tests for Part A: Split verification with dependencies."""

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
import comp_engine
import plan_engine
import safety
import sandbox
import session_store


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_dir: Path) -> Path:
    repo = tmp_dir / "proj"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")
    return repo


def _run_real_verify_in_mock_worker(work_dir: str, verify_cmd: str, files: dict[str, str], task_id: str) -> dict:
    """Write deterministic files in the worker's sandbox and execute real safety.run_safe_verify."""
    root = Path(work_dir)
    for rel, content in files.items():
        fp = root / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    v_code, v_out = (0, "OK")
    if verify_cmd:
        v_code, v_out = safety.run_safe_verify(verify_cmd, root, timeout=30)
    return {
        "task_id": task_id,
        "status": "pass" if v_code == 0 else "fail",
        "model_used": "fake/fast",
        "duration_sec": 0.05,
        "files_changed": sorted(files.keys()),
        "verify_exit_code": v_code,
        "verify_error_tail": "" if v_code == 0 else v_out,
    }


def _wait_terminal(store: session_store.SessionStore, timeout_sec: float = 12.0) -> dict:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        st = store.get_state()
        if st.get("comp_result") is not None and st.get("run_state") not in ("Running", "Comparing", "Planning"):
            return st
        time.sleep(0.05)
    raise AssertionError(f"Run did not settle cleanly; last state={store.get_state().get('run_state')}")


@pytest.mark.unit
class SplitDependenciesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_fake = os.environ.get("ORCH_FAKE")
        os.environ["ORCH_FAKE"] = "1"
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_split_dep_"))
        self.fake_home = self.tmp / "fake_home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self._home_patch = mock.patch("pathlib.Path.home", return_value=self.fake_home)
        self._home_patch.start()
        self.repo = _init_repo(self.tmp)

    def tearDown(self) -> None:
        self._home_patch.stop()
        if self._old_fake is None:
            os.environ.pop("ORCH_FAKE", None)
        else:
            os.environ["ORCH_FAKE"] = self._old_fake
        sandbox._rmtree_win(self.tmp)

    def test_repro_isolated_verify_fails_without_dep_and_plan_links_and_passes(self) -> None:
        """Reproduce missing-dep verify failure in bare sandbox, then pass with planner depends_on + seeded worktree."""
        snap = sandbox.snapshot_dirty_tree(self.repo, "precheck")
        self.assertIsNotNone(snap)
        base_commit, repo_root = snap

        # 1. Reproduction: running section 2's test_calc verify in an unseeded sandbox fails on missing calc module.
        bare_sb = sandbox.Sandbox.create(self.repo, "repro1", "agent-2", base_commit=base_commit, repo_root=repo_root)
        try:
            bare_res = _run_real_verify_in_mock_worker(
                str(bare_sb.agent_cwd),
                f'"{sys.executable}" -m unittest test_calc',
                {"test_calc.py": "import unittest\nimport calc\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(calc.add(2, 3), 5)\n"},
                "repro-t2",
            )
            self.assertEqual(bare_res["status"], "fail")
            self.assertNotEqual(bare_res["verify_exit_code"], 0)
            self.assertIn("calc", bare_res["verify_error_tail"])
        finally:
            bare_sb.cleanup(delete_branch=True)
        sandbox.cleanup_run(self.repo, "repro1")

        # 2. Fix with injected prompt_fn (model even omitted depends_on despite referencing calc.py):
        plan_json = json.dumps([
            {
                "title": "Implement calculator",
                "role": "Core",
                "tier": "fast",
                "subtask": "Create calc.py with add(a, b).",
                "target_files": ["calc.py"],
                "verify_cmd": f'"{sys.executable}" -m py_compile calc.py',
                "depends_on": [],
            },
            {
                "title": "Add calculator tests",
                "role": "Tests",
                "tier": "fast",
                "subtask": "Create test_calc.py that imports calc and tests calc.add.",
                "target_files": ["test_calc.py"],
                "verify_cmd": f'"{sys.executable}" -m unittest test_calc',
                "depends_on": [],
            },
        ])

        def _fake_prompt(prompt_txt: str, **_kw) -> str:
            if "comp_report" in prompt_txt:
                return "All checks look clean and verified."
            return plan_json

        seen_order: list[tuple[str, bool]] = []

        def _fake_worker(task_spec="", cwd="", tier="fast", target_files=None, verify_cmd="", task_id="", **_kw):
            cpath = Path(cwd)
            if "Implement calculator" in task_spec or (target_files and "calc.py" in target_files):
                seen_order.append(("agent-1", (cpath / "calc.py").exists()))
                return _run_real_verify_in_mock_worker(cwd, verify_cmd, {"calc.py": "def add(a, b):\n    return a + b\n"}, task_id)
            seen_order.append(("agent-2", (cpath / "calc.py").exists()))
            return _run_real_verify_in_mock_worker(
                cwd,
                verify_cmd,
                {
                    "test_calc.py": (
                        "import unittest\nimport calc\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_add(self): self.assertEqual(calc.add(2, 3), 5)\n"
                    )
                },
                task_id,
            )

        store = session_store.SessionStore(self.repo)
        store._prompt_fn = _fake_prompt
        try:
            with mock.patch("runner.run_worker", side_effect=_fake_worker):
                adapter = brain_adapter.StandaloneBrainAdapter(prompt_fn=_fake_prompt)
                plan_res = adapter.plan_prompt(
                    "Build calc.py and test_calc.py",
                    str(self.repo),
                    "split",
                    store.get_state()["agents"][:2],
                    "fake/brain",
                )
                rows = plan_res["rows"]
                self.assertEqual(len(rows), 2)
                self.assertIn("agent-1", rows[1]["depends_on"])

                with store._lock:
                    store._state["brain"]["active_prompt"] = "Build calc.py and test_calc.py"
                    store._state["brain"]["original_prompt"] = "Build calc.py and test_calc.py"
                    store._state["brain"]["plan"] = {"rows": rows, "approved": False}
                    store._state["brain"]["stage"] = "Plan"
                    store._state["run_state"] = "Planning"
                store.approve_plan(rows=rows)
                st = _wait_terminal(store)

            self.assertEqual(seen_order, [("agent-1", False), ("agent-2", True)])
            comp = st["comp_result"]
            self.assertEqual(comp["overall"], "PASS")
            self.assertEqual(st["run_state"], "Done")
            a2_state = next(a for a in st["agents"] if a["id"] == "agent-2")
            self.assertEqual(a2_state["files_changed"], ["test_calc.py"])
            staged_paths = {s["path"] for s in comp.get("staged_files") or []}
            self.assertEqual(staged_paths, {"calc.py", "test_calc.py"})
        finally:
            store.close()

    def test_unlinked_non_isolated_verify_reruns_on_integration_and_reports_depends_on(self) -> None:
        """If section 2 ran unlinked in parallel and failed on missing dep, integration re-verify passes and reports 'depends on Agent 1'."""
        snap = sandbox.snapshot_dirty_tree(self.repo, "int1")
        self.assertIsNotNone(snap)
        base_commit, repo_root = snap

        sb1 = sandbox.Sandbox.create(self.repo, "int1", "agent-1", base_commit=base_commit, repo_root=repo_root)
        sb2 = sandbox.Sandbox.create(self.repo, "int1", "agent-2", base_commit=base_commit, repo_root=repo_root)
        try:
            r1 = _run_real_verify_in_mock_worker(
                str(sb1.agent_cwd),
                f'"{sys.executable}" -m py_compile calc.py',
                {"calc.py": "def mul(a, b):\n    return a * b\n"},
                "t1",
            )
            m1 = sb1.finalize(target_files=["calc.py"])
            sb1.cleanup(delete_branch=False)

            r2 = _run_real_verify_in_mock_worker(
                str(sb2.agent_cwd),
                f'"{sys.executable}" -m unittest test_calc',
                {
                    "test_calc.py": (
                        "import unittest\nimport calc\n"
                        "class T(unittest.TestCase):\n"
                        "    def test_mul(self): self.assertEqual(calc.mul(3, 4), 12)\n"
                    )
                },
                "t2",
            )
            self.assertEqual(r2["status"], "fail")
            m2 = sb2.finalize(target_files=["test_calc.py"])
            sb2.cleanup(delete_branch=False)

            agents = [
                {
                    "id": "agent-1",
                    "name": "Agent 1",
                    "assigned": True,
                    "status": r1["status"],
                    "model_used": "fake/fast",
                    "verify_cmd": f'"{sys.executable}" -m py_compile calc.py',
                    "verify_exit_code": r1["verify_exit_code"],
                    "verify_error": "",
                    "files_changed": m1["files_changed"],
                    "branch": m1["branch"],
                    "snapshots": m1["snapshots"],
                    "target_files": ["calc.py"],
                    "depends_on": [],
                },
                {
                    "id": "agent-2",
                    "name": "Agent 2",
                    "assigned": True,
                    "status": r2["status"],
                    "model_used": "fake/fast",
                    "verify_cmd": f'"{sys.executable}" -m unittest test_calc',
                    "verify_exit_code": r2["verify_exit_code"],
                    "verify_error": r2["verify_error_tail"],
                    "files_changed": m2["files_changed"],
                    "branch": m2["branch"],
                    "snapshots": m2["snapshots"],
                    "target_files": ["test_calc.py"],
                    "depends_on": [],
                },
            ]
            comp = comp_engine.integrate_split(
                str(self.repo), "int1", agents, base_commit=base_commit, repo_root=repo_root
            )
            self.assertEqual(comp["overall"], "PASS")
            self.assertEqual(comp["failing_agents"], [])
            row2 = next(r for r in comp["rows"] if r["agent_id"] == "agent-2")
            self.assertTrue(row2["verify_passed"])
            self.assertEqual(row2["verify_status_label"], "depends on Agent 1")
            staged_paths = {s["path"] for s in comp["staged_files"]}
            self.assertEqual(staged_paths, {"calc.py", "test_calc.py"})
        finally:
            sandbox.cleanup_run(self.repo, "int1")

    def test_independent_sections_run_in_parallel(self) -> None:
        """Sections with no dependencies must overlap concurrently in execute_dag."""
        barrier = threading.Barrier(2, timeout=2.0)
        nodes = [
            {"id": "agent-1", "depends_on": [], "status": "pending"},
            {"id": "agent-2", "depends_on": [], "status": "pending"},
        ]

        def _parallel_worker(node: dict) -> dict:
            barrier.wait()
            return {"status": "pass", "id": node["id"]}

        out = plan_engine.execute_dag(nodes, max_parallel=2, run_fn=_parallel_worker)
        self.assertTrue(all(n["status"] == "pass" for n in out))

    def test_upstream_failure_attributes_only_to_dependency(self) -> None:
        """If upstream dependency fails, downstream is marked blocked ('depends on Agent 1') and only upstream is retried."""
        nodes = [
            {"id": "agent-1", "depends_on": [], "status": "pending"},
            {"id": "agent-2", "depends_on": ["agent-1"], "status": "pending"},
        ]

        def _fail_first(node: dict) -> dict:
            if node["id"] == "agent-1":
                return {"status": "fail", "verify_exit_code": 1, "verify_error": "SyntaxError in calc.py"}
            raise AssertionError("Downstream dependent agent-2 must not run when agent-1 fails")

        done_nodes = plan_engine.execute_dag(nodes, max_parallel=2, run_fn=_fail_first)
        n2 = next(n for n in done_nodes if n["id"] == "agent-2")
        self.assertEqual(n2["status"], "blocked")
        self.assertEqual(n2["result"].get("blocked_by"), ["agent-1"])

        agents = [
            {
                "id": "agent-1",
                "name": "Agent 1",
                "assigned": True,
                "status": "fail",
                "model_used": "fake/fast",
                "verify_cmd": "python -m py_compile calc.py",
                "verify_exit_code": 1,
                "verify_error": "SyntaxError",
                "files_changed": [],
                "depends_on": [],
            },
            {
                "id": "agent-2",
                "name": "Agent 2",
                "assigned": True,
                "status": "blocked",
                "blocked_by": n2["result"]["blocked_by"],
                "model_used": "fake/fast",
                "verify_cmd": "python -m unittest test_calc",
                "verify_exit_code": None,
                "verify_error": n2["result"]["error"],
                "files_changed": [],
                "depends_on": ["agent-1"],
            },
        ]
        comp = comp_engine._build_split_result(agents, [], [], "", [], False, 1)
        self.assertEqual(comp["overall"], "FAIL")
        self.assertEqual([f["agent_id"] for f in comp["failing_agents"]], ["agent-1"])
        row2 = next(r for r in comp["rows"] if r["agent_id"] == "agent-2")
        self.assertEqual(row2["failure_kind"], "blocked_by_dependency")
        self.assertEqual(row2["verify_status_label"], "depends on Agent 1")

        report = comp_engine.build_comp_report(comp, agents, "Build calc and tests")
        review = brain_adapter.StandaloneBrainAdapter().review(report, "Build calc and tests", agents, "fake/brain", str(self.repo))
        self.assertEqual(review["retry_agent_id"], "agent-1")

    def test_plan_verify_warning_detects_cross_section_files(self) -> None:
        """Plan card annotation warns when a verify_cmd references files owned by another section."""
        rows = [
            {
                "id": "agent-1",
                "agent_id": "agent-1",
                "title": "Core",
                "target_files": ["calc.py"],
                "verify_cmd": f'"{sys.executable}" -m py_compile calc.py',
                "depends_on": [],
            },
            {
                "id": "agent-2",
                "agent_id": "agent-2",
                "title": "Verify",
                "target_files": ["test_calc.py"],
                "verify_cmd": f'"{sys.executable}" -m py_compile calc.py test_calc.py',
                "depends_on": [],
            },
        ]
        agents = [{"id": "agent-1", "name": "Agent 1"}, {"id": "agent-2", "name": "Agent 2"}]
        warns = plan_engine.annotate_plan_rows(rows, agents=agents, cwd=self.repo)
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0]["agent_id"], "agent-2")
        self.assertEqual(warns[0]["dep_id"], "agent-1")
        self.assertEqual(warns[0]["files"], ["calc.py"])
        self.assertFalse(warns[0]["already_dependent"])

    def test_copy_sandbox_dep_snapshots_fallback(self) -> None:
        """Non-git copy sandbox applies upstream dep_snapshots and excludes them from child's files_changed."""
        nongit = self.tmp / "nongit"
        nongit.mkdir(parents=True, exist_ok=True)
        (nongit / "README.md").write_text("hi\n", encoding="utf-8")

        sb2 = sandbox.Sandbox.create(
            nongit,
            "cp1",
            "agent-2",
            dep_snapshots=[{"calc.py": "def sub(a, b): return a - b\n"}],
        )
        try:
            self.assertTrue((sb2.agent_cwd / "calc.py").is_file())
            (sb2.agent_cwd / "test_calc.py").write_text("import calc\nassert calc.sub(5, 2) == 3\n", encoding="utf-8")
            metrics = sb2.finalize(target_files=["test_calc.py"])
            self.assertEqual(metrics["files_changed"], ["test_calc.py"])
            self.assertEqual(metrics["out_of_scope_files"], [])
        finally:
            sb2.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)

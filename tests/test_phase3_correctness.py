"""Phase 3 correctness tests covering 3a-3i."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import comp_engine
import fs_utils
import plan_engine
import runner
import safety
import sandbox
import session_store
import ui_server


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=True)
    return proc.stdout.strip()


async def _asgi(app, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    raw_body = json.dumps(body).encode("utf-8") if body is not None else b""
    low_keys = {k.lower() for k in (headers or {})}
    hdrs: list[tuple[bytes, bytes]] = [(b"origin", b"http://127.0.0.1:7860")] if "origin" not in low_keys else []
    if method.upper() in ("POST", "DELETE", "PUT", "PATCH"):
        tok = getattr(getattr(app, "state", None), "orch_token", "")
        if tok and "x-orch-token" not in low_keys:
            hdrs.append((b"x-orch-token", tok.encode("ascii")))
    if body is not None:
        hdrs.append((b"content-type", b"application/json"))
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("ascii"), v.encode("ascii")))
    raw_p, qs = path.split("?", 1) if "?" in path else (path, "")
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
            return {"type": "http.request", "body": raw_body, "more_body": False}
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
    return status, json.loads(raw) if raw else {}


@pytest.mark.e2e
class Phase3CorrectnessTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self._old_env = {k: os.environ.get(k) for k in ("ORCH_FAKE", "ORCH_FAKE_DELAY")}
        os.environ["ORCH_FAKE"] = "1"
        os.environ["ORCH_FAKE_DELAY"] = "0.02"
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_p3_"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        _git(self.repo, "init")
        _git(self.repo, "config", "user.name", "Tester")
        _git(self.repo, "config", "user.email", "test@local")
        (self.repo / "shared.py").write_text("BASE_VAL = 0\n", encoding="utf-8")
        (self.repo / "clean_b.py").write_text("B_VAL = 0\n", encoding="utf-8")
        (self.repo / "app.py").write_text("APP_VAL = 1\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")
        self.stores: list[session_store.SessionStore] = []

    def tearDown(self) -> None:
        for st in self.stores:
            try:
                st.stop()
            except Exception:
                pass
            try:
                st.close()
            except Exception:
                pass
        sandbox.cleanup_orphaned_worktrees(self.repo, require_lock=False)
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def _new_store(self) -> session_store.SessionStore:
        st = session_store.SessionStore(str(self.repo))
        self.stores.append(st)
        return st

    def test_3a_three_agent_split_conflict_never_silently_merged_and_manual_resolve(self) -> None:
        base_commit, repo_root = sandbox.snapshot_dirty_tree(self.repo, "r3a")
        sb_a = sandbox.Sandbox.create(self.repo, "r3a", "agent-1", base_commit=base_commit, repo_root=repo_root)
        sb_b = sandbox.Sandbox.create(self.repo, "r3a", "agent-2", base_commit=base_commit, repo_root=repo_root)
        sb_c = sandbox.Sandbox.create(self.repo, "r3a", "agent-3", base_commit=base_commit, repo_root=repo_root)
        try:
            (sb_a.agent_cwd / "shared.py").write_text("BASE_VAL = 101\n", encoding="utf-8")
            (sb_b.agent_cwd / "clean_b.py").write_text("B_VAL = 202\n", encoding="utf-8")
            (sb_c.agent_cwd / "shared.py").write_text("BASE_VAL = 303\n", encoding="utf-8")
            ma = sb_a.finalize()
            mb = sb_b.finalize()
            mc = sb_c.finalize()
        finally:
            sb_a.cleanup(delete_branch=False)
            sb_b.cleanup(delete_branch=False)
            sb_c.cleanup(delete_branch=False)

        agents = [
            {
                "id": "agent-1", "name": "Agent 1", "assigned": True, "status": "pass",
                "verify_cmd": "python -m py_compile shared.py", "verify_exit_code": 0,
                **ma, "files_changed": ma["files_changed"], "diff": ma["diff_preview"],
            },
            {
                "id": "agent-2", "name": "Agent 2", "assigned": True, "status": "pass",
                "verify_cmd": "python -m py_compile clean_b.py", "verify_exit_code": 0,
                **mb, "files_changed": mb["files_changed"], "diff": mb["diff_preview"],
            },
            {
                "id": "agent-3", "name": "Agent 3", "assigned": True, "status": "pass",
                "verify_cmd": "python -m py_compile shared.py", "verify_exit_code": 0,
                **mc, "files_changed": mc["files_changed"], "diff": mc["diff_preview"],
            },
        ]
        res = comp_engine.integrate_split(str(self.repo), "r3a", agents, base_commit=base_commit, repo_root=repo_root)
        self.assertEqual(res["overall"], "NEEDS ATTENTION")
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertEqual(res["conflicts"][0]["path"], "shared.py")
        # Conflicted file MUST NOT be counted as merged or staged
        self.assertIn("clean_b.py", res["merged_files"])
        self.assertNotIn("shared.py", res["merged_files"])
        self.assertNotIn("shared.py", [s["path"] for s in res["staged_files"]])

        # Resolve manually and re-verify
        res2 = comp_engine.resolve_and_reverify_split(
            str(self.repo),
            "r3a",
            res,
            agents,
            "shared.py",
            "manual",
            "BASE_VAL = 999\n",
            base_commit=base_commit,
            repo_root=repo_root,
        )
        self.assertEqual(res2["overall"], "PASS")
        self.assertTrue(res2["integrated_verify_passed"])
        self.assertIn("shared.py", res2["merged_files"])
        self.assertEqual(res2["conflicts"][0]["resolution"], "manual")

    def test_3b_failed_integrated_verify_marks_staged_unverified(self) -> None:
        base_commit, repo_root = sandbox.snapshot_dirty_tree(self.repo, "r3b")
        sb_a = sandbox.Sandbox.create(self.repo, "r3b", "agent-1", base_commit=base_commit, repo_root=repo_root)
        try:
            (sb_a.agent_cwd / "app.py").write_text("APP_VAL = 1\n", encoding="utf-8")
            ma = sb_a.finalize()
        finally:
            sb_a.cleanup(delete_branch=False)

        agents = [
            {
                "id": "agent-1", "name": "Agent 1", "assigned": True, "status": "pass",
                "verify_cmd": "python -m unittest tests_nonexistent.py", "verify_exit_code": 0,
                **ma, "files_changed": ["app.py"], "diff": ma["diff_preview"],
            },
        ]
        res = comp_engine.integrate_split(str(self.repo), "r3b", agents, base_commit=base_commit, repo_root=repo_root)
        self.assertEqual(res["overall"], "FAIL")
        self.assertFalse(res["integrated_verify_passed"])
        self.assertTrue(res["staged_unverified"])
        for s in res["staged_files"]:
            self.assertFalse(s["verified"])

    def test_3c_race_persists_large_file_beyond_256kb_ram_and_enforces_cap(self) -> None:
        st = self._new_store()
        big_rel = "big_race.txt"
        big_text = "x" * (310 * 1024) + "\n"
        work_sb = sandbox.Sandbox.create(self.repo, "r3c", "agent-1")
        try:
            (work_sb.agent_cwd / big_rel).write_text(big_text, encoding="utf-8")
            m = comp_engine.persist_race_outputs(
                self.repo, "r3c", "agent-1", work_sb.agent_cwd, [big_rel], []
            )
            self.assertFalse(m["exceeded_cap"])
            comp = comp_engine.compare_race(
                str(self.repo),
                [{"id": "agent-1", "name": "Agent 1", "assigned": True, "status": "pass", "verify_exit_code": 0, "files_changed": [big_rel], "snapshots": {}}],
                winner_id="agent-1",
                run_id="r3c",
            )
        finally:
            work_sb.cleanup(delete_branch=True)

        # Worktree was deleted, yet Race staged output >256KB applies cleanly from .orch/outputs/
        self.assertFalse(work_sb.worktree_root.exists())
        self.assertTrue((self.repo / ".orch" / "outputs" / "r3c" / "agent-1" / "manifest.json").is_file())
        with st._lock:
            st._state["run_id"] = "r3c"
            st._state["comp_mode"] = "race"
            st._state["comp_result"] = comp
        out = st.apply_output(confirmed=True, overwrite_files=[big_rel])
        self.assertIn(big_rel, out["applied"])
        self.assertEqual(len((self.repo / big_rel).read_text(encoding="utf-8")), len(big_text))

        # Test size cap error
        cap_sb = sandbox.Sandbox.create(self.repo, "r3cap", "agent-2")
        try:
            (cap_sb.agent_cwd / "huge.txt").write_bytes(b"z" * 2048)
            m_cap = comp_engine.persist_race_outputs(
                self.repo, "r3cap", "agent-2", cap_sb.agent_cwd, ["huge.txt"], [], max_total_bytes=1024
            )
            self.assertTrue(m_cap["exceeded_cap"])
            comp_cap = comp_engine.compare_race(
                str(self.repo),
                [{"id": "agent-2", "name": "Agent 2", "assigned": True, "status": "pass", "verify_exit_code": 0, "files_changed": ["huge.txt"], "snapshots": {}}],
                winner_id="agent-2",
                run_id="r3cap",
            )
            self.assertIn("exceeds size cap", comp_cap["staged_error"])
        finally:
            cap_sb.cleanup(delete_branch=True)

    def test_3d_sse_overflow_emits_resync_without_dropping_silently(self) -> None:
        st = self._new_store()

        async def _run() -> list[str]:
            loop = asyncio.get_running_loop()
            q = st.subscribe(loop)
            try:
                for i in range(1000):
                    st._emit("agent.log", {"agent_id": "agent-1", "chunk": f"line {i}"})
                await asyncio.sleep(0.05)
                events = []
                while not q.empty():
                    events.append(q.get_nowait()["event"])
                return events
            finally:
                st.unsubscribe(loop, q)

        ev_names = asyncio.run(_run())
        self.assertIn("resync", ev_names)

    def test_3e_limits_config_and_manual_plus_mcp_retry_caps(self) -> None:
        cfg = runner.load_config()
        for k in ("max_total_run_sec", "max_parallel_agents", "max_retries", "max_context_tokens"):
            self.assertIn(k, cfg)

        st = self._new_store()
        with st._lock:
            st._state["max_retries"] = 1
            st._state["retry_counts"] = {"agent-1": 1}
            st._state["agents"][0]["subtask"] = "Fix bug"
        with self.assertRaises(ValueError):
            st.retry_agent("agent-1", "again")

        # plan_engine.retry_node respects max_retries too (wait for initial run thread to finish)
        p = plan_engine.submit_plan(str(self.repo), nodes=[{"title": "T1", "task_spec": "edit", "target_files": ["app.py"]}])
        pid = p["plan_id"]
        import time as _t
        for _ in range(100):
            cur = plan_engine.get_plan(str(self.repo), pid)
            if cur and cur.get("status") in ("pass", "fail"):
                break
            _t.sleep(0.05)
        loaded = plan_engine._load(str(self.repo), pid)
        loaded["nodes"][0]["attempts"] = int(cfg["max_retries"])
        plan_engine._save(str(self.repo), loaded)
        with self.assertRaises(ValueError):
            plan_engine.retry_node(str(self.repo), pid, "n1", instruction="retry")

    def test_3f_second_tab_rejected_while_run_active(self) -> None:
        st = self._new_store()
        app = ui_server.create_app(str(self.repo), store=st)
        c1, _ = asyncio.run(_asgi(app, "POST", "/api/task", {"prompt": "Implement X"}, headers={"X-Orch-Tab": "tab-alpha"}))
        self.assertEqual(c1, 202)
        c2, d2 = asyncio.run(_asgi(app, "POST", "/api/task", {"prompt": "Hijack"}, headers={"X-Orch-Tab": "tab-beta"}))
        self.assertEqual(c2, 409)
        self.assertIn("another tab", d2["error"])
        c3, d3 = asyncio.run(_asgi(app, "POST", "/api/project", {"cwd": str(self.repo)}, headers={"X-Orch-Tab": "tab-beta"}))
        self.assertEqual(c3, 409)
        self.assertIn("another tab", d3["error"])
        asyncio.run(_asgi(app, "POST", "/api/stop", {}, headers={"X-Orch-Tab": "tab-alpha"}))

    def test_3h_context_paths_and_snippets_passed_to_live_worker_prompt(self) -> None:
        st = self._new_store()
        st.attach_context(["app.py"])
        captured_prompts: list[str] = []

        class _FakeProc:
            def __init__(self, cmd, **kw):
                self.pid = 999999
                self.returncode = 0
                self.stdout = iter(["ok\n"])
                self.stderr = iter([])
                self._buf = []
                parent = self

                class _In:
                    def write(self, s):
                        parent._buf.append(s)
                    def close(self):
                        captured_prompts.append("".join(parent._buf))

                self.stdin = _In()

            def poll(self):
                return 0

        orig_popen = subprocess.Popen
        orig_which = shutil.which

        def _fake_which(name, *a, **kw):
            if "opencode" in str(name).lower():
                return "opencode"
            return orig_which(name, *a, **kw)

        def _fake_popen(cmd, **kw):
            if cmd and str(cmd[0]).lower().endswith("opencode"):
                return _FakeProc(cmd, **kw)
            return orig_popen(cmd, **kw)

        old_fake = os.environ.pop("ORCH_FAKE", None)
        try:
            with mock.patch("runner.shutil.which", side_effect=_fake_which), \
                 mock.patch("runner.subprocess.Popen", side_effect=_fake_popen), \
                 mock.patch("safety.attach_to_job"), \
                 mock.patch("safety.register_pid"), \
                 mock.patch("safety.unregister_pid"):
                with st._lock:
                    st._state["agents"][0]["subtask"] = "Update app"
                    st._state["agents"][0]["model"] = "google/gemini-3.6-flash"
                st._run_one_agent("agent-1")
        finally:
            if old_fake is not None:
                os.environ["ORCH_FAKE"] = old_fake

        self.assertTrue(captured_prompts)
        self.assertIn("Attached context paths: app.py", captured_prompts[0])
        self.assertIn("APP_VAL = 1", captured_prompts[0])

    def test_3i_cleanup_helpers_remove_tmp_race_attachments_and_compare_split_deleted(self) -> None:
        self.assertFalse(hasattr(comp_engine, "compare_split"))
        st = self._new_store()
        app = ui_server.create_app(str(self.repo), store=st)

        # .orch/tmp removed after snapshot_dirty_tree
        sandbox.snapshot_dirty_tree(self.repo, "r3i")
        self.assertFalse((self.repo / ".orch" / "tmp").exists())

        # stale .agent-orch/race removed on cleanup
        stale_race = self.repo / ".agent-orch" / "race" / "old"
        stale_race.mkdir(parents=True, exist_ok=True)
        (stale_race / "x.txt").write_text("old", encoding="utf-8")
        sandbox.cleanup_orphaned_worktrees(self.repo, require_lock=False)
        self.assertFalse((self.repo / ".agent-orch" / "race").exists())

        # upload + clear attachments endpoint
        st.upload_attachment("notes.txt", b"hello attachment")
        self.assertEqual(len(st.get_state()["brain"]["context_files"]), 1)
        code, cleared = asyncio.run(_asgi(app, "POST", "/api/context/clear", {}))
        self.assertEqual(code, 200)
        self.assertEqual(cleared["brain"]["context_files"], [])
        self.assertFalse((self.repo / ".orch" / "attachments").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)

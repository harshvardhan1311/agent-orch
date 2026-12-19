"""Deterministic E2E tests (Parts A-G) using ORCH_FAKE=1 (no external model calls)."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import sandbox
import session_store
import ui_server


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")


async def _asgi(app, method: str, path: str, payload: dict | None = None, headers: dict | None = None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    hdrs = [(b"content-type", b"application/json")] if payload is not None else []
    low_keys = {k.lower() for k in (headers or {})}
    if method.upper() in ("POST", "DELETE", "PUT", "PATCH"):
        if "origin" not in low_keys:
            hdrs.append((b"origin", b"http://127.0.0.1:7860"))
        tok = getattr(getattr(app, "state", None), "orch_token", "")
        if tok and "x-orch-token" not in low_keys:
            hdrs.append((b"x-orch-token", tok.encode("ascii")))
    for k, v in (headers or {}).items():
        hdrs.append((k.lower().encode("ascii"), v.encode("ascii")))
    if "?" in path:
        raw_p, qs = path.split("?", 1)
    else:
        raw_p, qs = path, ""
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
            return {"type": "http.request", "body": body, "more_body": False}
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
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw


def _wait_until(store: session_store.SessionStore, pred, timeout: float = 30.0) -> dict:
    return store.wait_for(pred, timeout=timeout)


@pytest.mark.e2e
class AgentOrchE2ETests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self._env_patch = mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_DELAY": "0.05"})
        self._env_patch.start()
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_e2e_"))
        self._stores: list[session_store.SessionStore] = []
        self._orig_store_init = session_store.SessionStore.__init__

        test_ref = self

        def _tracked_init(st_self, *a, **kw):
            test_ref._orig_store_init(st_self, *a, **kw)
            test_ref._stores.append(st_self)

        self._store_patch = mock.patch.object(session_store.SessionStore, "__init__", _tracked_init)
        self._store_patch.start()
        _git(["init"], self.tmp)
        _git(["config", "user.name", "Test"], self.tmp)
        _git(["config", "user.email", "test@local"], self.tmp)
        (self.tmp / "app.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
        (self.tmp / "shared.py").write_text("VAL = 0\n", encoding="utf-8")
        (self.tmp / "tests").mkdir()
        (self.tmp / "tests" / "test_app.py").write_text("import app\nassert app.greet() == 'hi'\n", encoding="utf-8")
        _git(["add", "."], self.tmp)
        _git(["commit", "-m", "init"], self.tmp)

    def tearDown(self) -> None:
        self._store_patch.stop()
        for st in self._stores:
            try:
                st.stop()
            except Exception:
                pass
            try:
                st.close()
            except Exception:
                pass
        sandbox.cleanup_orphaned_worktrees(self.tmp)
        sandbox._rmtree_win(self.tmp)
        if self.tmp.exists():
            time.sleep(0.25)
            sandbox._rmtree_win(self.tmp)
        self._env_patch.stop()
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def test_01_split_happy_path_through_brain_final(self) -> None:
        store = session_store.SessionStore(str(self.tmp))
        app = ui_server.create_app(str(self.tmp), store=store)

        st_code, _ = asyncio.run(_asgi(app, "POST", "/api/task", {"prompt": "Implement feature X and verify"}))
        self.assertEqual(st_code, 202)
        st = _wait_until(store, lambda s: s["run_state"] == "Planning" and s["brain"]["plan"])
        self.assertEqual(st["brain"]["stage"], "Plan")

        # Approve plan and run isolated Split worktrees -> comp -> Brain review -> Final
        st_code, _ = asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
        self.assertEqual(st_code, 202)
        st = _wait_until(store, lambda s: s["run_state"] in ("Done", "Error") and s["brain"]["stage"] == "Final")
        self.assertEqual(st["run_state"], "Done")
        self.assertEqual(st["comp_result"]["overall"], "PASS")
        self.assertIsNotNone(st["comp_report"])
        self.assertTrue(any(m.get("kind") == "comp_report" for m in st["brain"]["messages"]))
        self.assertIn("Final Output", st["output"]["final_text"])

        # Zero stray worktrees in git worktree list
        wt_out = _git(["worktree", "list", "--porcelain"], self.tmp).stdout
        self.assertNotIn(".orch", wt_out)

        # Workspace untouched until confirmed Apply
        self.assertEqual((self.tmp / "app.py").read_text(encoding="utf-8"), "def greet():\n    return 'hi'\n")
        st_code, apply_res = asyncio.run(_asgi(app, "POST", "/api/output/apply", {"confirmed": True}))
        self.assertEqual(st_code, 200)
        self.assertTrue(apply_res["output"]["applied"])

    def test_02_split_overlapping_edits_conflict_resolve_verify_final(self) -> None:
        store = session_store.SessionStore(str(self.tmp))
        app = ui_server.create_app(str(self.tmp), store=store)

        with store._lock:
            store._state["brain"]["active_prompt"] = "Update shared.py"
            store._state["brain"]["plan"] = {
                "approved": False,
                "rows": [
                    {
                        "id": "agent-1", "title": "Branch A", "role": "Core", "agent_id": "agent-1",
                        "model": "google/gemini-3.6-flash",
                        "subtask": "[FAKE_WRITE=shared.py:VAL = 101] Set VAL=101",
                        "target_files": ["shared.py"], "verify_cmd": "", "depends_on": [],
                    },
                    {
                        "id": "agent-2", "title": "Branch B", "role": "Implementer", "agent_id": "agent-2",
                        "model": "nvidia/z-ai/glm-5.3-flash",
                        "subtask": "[FAKE_WRITE=shared.py:VAL = 202] Set VAL=202",
                        "target_files": ["shared.py"], "verify_cmd": "python -c \"import shared; assert shared.VAL == 202\"", "depends_on": [],
                    },
                ],
            }
        st_pre, _ = asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
        self.assertEqual(st_pre, 400)  # Custom python -c verify_cmd needs approval first
        asyncio.run(_asgi(app, "POST", "/api/verify/approve", {"command": "python -c \"import shared; assert shared.VAL == 202\""}))
        st_apv, _ = asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
        self.assertEqual(st_apv, 202)
        st = _wait_until(store, lambda s: s["comp_result"] is not None and s["brain"]["stage"] == "Final")
        self.assertEqual(st["comp_result"]["overall"], "NEEDS ATTENTION")
        conflicts = st["comp_result"]["conflicts"]
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["path"], "shared.py")

        # Cannot apply while unresolved conflict exists
        code_bad, _ = asyncio.run(_asgi(app, "POST", "/api/output/apply", {"confirmed": True}))
        self.assertEqual(code_bad, 400)

        # Resolve choosing Keep B (VAL = 202) -> runs integrated verify_cmd -> Brain review -> Final
        code_res, resolved_state = asyncio.run(_asgi(app, "POST", "/api/comp/resolve", {"path": "shared.py", "choice": "keep_b"}))
        self.assertEqual(code_res, 200)
        self.assertEqual(resolved_state["comp_result"]["overall"], "PASS")
        self.assertEqual(resolved_state["run_state"], "Done")
        self.assertEqual(resolved_state["brain"]["stage"], "Final")

        code_app, _ = asyncio.run(_asgi(app, "POST", "/api/output/apply", {"confirmed": True}))
        self.assertEqual(code_app, 200)
        self.assertIn("202", (self.tmp / "shared.py").read_text(encoding="utf-8"))

    def test_03_race_three_candidates_pick_winner_brain_review_final(self) -> None:
        store = session_store.SessionStore(str(self.tmp))
        app = ui_server.create_app(str(self.tmp), store=store)

        asyncio.run(_asgi(app, "POST", "/api/comp/mode", {"mode": "race"}))
        asyncio.run(_asgi(app, "POST", "/api/task", {"prompt": "Implement fast parser in app.py"}))
        _wait_until(store, lambda s: s["run_state"] == "Planning" and s["brain"]["plan"])
        asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
        st = _wait_until(store, lambda s: s["run_state"] == "Done" and s["brain"]["stage"] == "Final")
        self.assertEqual(st["comp_result"]["mode"], "race")
        self.assertEqual(len(st["comp_result"]["candidates"]), 3)

        # Pick agent-2 explicitly -> triggers Brain review, does NOT apply to workspace yet
        code_pick, st2 = asyncio.run(_asgi(app, "POST", "/api/comp/mode", {"mode": "race", "select_winner": "agent-2"}))
        self.assertEqual(code_pick, 200)
        self.assertEqual(st2["comp_result"]["winner_id"], "agent-2")
        self.assertFalse(st2["output"]["applied"])
        self.assertEqual((self.tmp / "app.py").read_text(encoding="utf-8"), "def greet():\n    return 'hi'\n")

        # Confirmed apply writes winner
        code_ok, st3 = asyncio.run(_asgi(app, "POST", "/api/output/apply", {"confirmed": True}))
        self.assertEqual(code_ok, 200)
        self.assertTrue(st3["output"]["applied"])

    def test_04_remove_running_agent_kills_cleans_worktree_unassigns_and_undo(self) -> None:
        store = session_store.SessionStore(str(self.tmp))
        app = ui_server.create_app(str(self.tmp), store=store)
        with store._lock:
            store._state["brain"]["active_prompt"] = "Chain 3 agents"
            store._state["brain"]["plan"] = {
                "approved": False,
                "rows": [
                    {"id": "agent-1", "title": "A1", "role": "Core", "agent_id": "agent-1", "model": "Auto", "subtask": "[FAKE_DELAY=0.05] A1", "target_files": ["a.py"], "verify_cmd": "", "depends_on": []},
                    {"id": "agent-2", "title": "A2", "role": "Impl", "agent_id": "agent-2", "model": "Auto", "subtask": "[FAKE_DELAY=4.0] Slow A2", "target_files": ["b.py"], "verify_cmd": "", "depends_on": ["agent-1"]},
                    {"id": "agent-3", "title": "A3", "role": "Ver", "agent_id": "agent-3", "model": "Auto", "subtask": "[FAKE_DELAY=0.05] A3", "target_files": ["c.py"], "verify_cmd": "", "depends_on": ["agent-2"]},
                ],
            }
        asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
        _wait_until(store, lambda s: any(a["id"] == "agent-2" and a["status"] == "running" for a in s["agents"]))
        wt_a2 = self.tmp / ".orch" / "work" / store._state["run_id"] / "agent-2"
        self.assertTrue(wt_a2.exists())

        # Remove running agent-2
        code_rm, rm_res = asyncio.run(_asgi(app, "DELETE", "/api/agents/agent-2"))
        self.assertEqual(code_rm, 200)
        self.assertFalse(wt_a2.exists())
        st_rm = rm_res["state"]
        self.assertFalse(any(a["id"] == "agent-2" for a in st_rm["agents"]))
        row_a2 = st_rm["brain"]["plan"]["rows"][1]
        self.assertEqual(row_a2["agent_id"], "")  # Unassigned
        row_a3 = st_rm["brain"]["plan"]["rows"][2]
        self.assertIn("agent-1", row_a3["depends_on"])  # DAG re-pointed!

        # Undo restores agent-2 and plan assignment
        code_undo, undo_res = asyncio.run(_asgi(app, "POST", "/api/agents/agent-2/restore", {}))
        self.assertEqual(code_undo, 200)
        st_undo = undo_res["state"]
        self.assertTrue(any(a["id"] == "agent-2" for a in st_undo["agents"]))
        self.assertEqual(st_undo["brain"]["plan"]["rows"][1]["agent_id"], "agent-2")

        # Cleanup wait for pipeline
        _wait_until(store, lambda s: s["run_state"] in ("Done", "Error", "Idle"))

    def test_05_project_directory_init_git_context_attach_at_and_drop(self) -> None:
        proj2 = Path(tempfile.mkdtemp(prefix="orch_proj2_"))
        try:
            (proj2 / "main.py").write_text("def run():\n    return 42\n", encoding="utf-8")
            store = session_store.SessionStore(str(self.tmp))
            app = ui_server.create_app(str(self.tmp), store=store)

            # Browse & validate non-git directory
            c1, b_res = asyncio.run(_asgi(app, "GET", f"/api/fs/browse?path={proj2}"))
            self.assertEqual(c1, 200)
            self.assertTrue(b_res["exists"])
            self.assertFalse(b_res["is_git_repo"])

            # Initialize git explicitly
            c2, g_res = asyncio.run(_asgi(app, "POST", "/api/project/init-git", {"cwd": str(proj2)}))
            self.assertEqual(c2, 200)
            self.assertTrue(g_res["directory"]["is_git_repo"])

            # Switch project
            c3, p_res = asyncio.run(_asgi(app, "POST", "/api/project", {"cwd": str(proj2)}))
            self.assertEqual(c3, 200)
            self.assertEqual(Path(p_res["cwd"]).resolve(), proj2.resolve())

            # @ search & attach context
            c4, t_res = asyncio.run(_asgi(app, "GET", "/api/fs/tree?q=main"))
            self.assertEqual(c4, 200)
            self.assertTrue(any(it["path"] == "main.py" for it in t_res["items"]))

            c5, att_res = asyncio.run(_asgi(app, "POST", "/api/context/attach", {"paths": ["main.py"]}))
            self.assertEqual(c5, 200)
            self.assertEqual(att_res["brain"]["context_files"][0]["path"], "main.py")

            # Drag-and-drop upload stored strictly inside .orch/attachments/
            c6, up_res = asyncio.run(_asgi(app, "POST", "/api/context/upload", {"filename": "notes.md", "content": "# Notes\n"}))
            self.assertEqual(c6, 201)
            att_rel = up_res["attachment"]["path"]
            self.assertTrue(att_rel.startswith(".orch/attachments/"))
            self.assertTrue((proj2 / att_rel).is_file())

            # Remove from recent list NEVER deletes files on disk
            c7, _ = asyncio.run(_asgi(app, "POST", "/api/project/remove-recent", {"cwd": str(proj2)}))
            self.assertEqual(c7, 200)
            self.assertTrue((proj2 / "main.py").is_file())
        finally:
            try:
                store.close()
            except Exception:
                pass
            sandbox.cleanup_orphaned_worktrees(proj2)
            sandbox._rmtree_win(proj2)

    def test_06_security_traversal_symlink_escape_and_secret_rejection(self) -> None:
        outside = Path(tempfile.mkdtemp(prefix="orch_outside_"))
        try:
            (outside / "secret.txt").write_text("OUTSIDE_SECRET", encoding="utf-8")
            (self.tmp / ".env").write_text("API_KEY=123456\n", encoding="utf-8")
            (self.tmp / "server.pem").write_text("PRIVATE KEY\n", encoding="utf-8")
            (self.tmp / "id_rsa").write_text("SSH KEY\n", encoding="utf-8")

            store = session_store.SessionStore(str(self.tmp))
            app = ui_server.create_app(str(self.tmp), store=store)

            # Secret files marked excluded in tree and rejected on read/attach
            c_tree, tree = asyncio.run(_asgi(app, "GET", "/api/fs/tree"))
            self.assertEqual(c_tree, 200)
            by_name = {it["name"]: it for it in tree["items"]}
            self.assertTrue(by_name[".env"]["excluded"])
            self.assertTrue(by_name["server.pem"]["excluded"])
            self.assertTrue(by_name["id_rsa"]["excluded"])

            for forbidden in (".env", "server.pem", "id_rsa", "../secret.txt", "..\\secret.txt"):
                c_read, _ = asyncio.run(_asgi(app, "GET", f"/api/fs/read?path={forbidden}"))
                self.assertEqual(c_read, 403, f"Expected 403 reading {forbidden}")
                c_att, _ = asyncio.run(_asgi(app, "POST", "/api/context/attach", {"paths": [forbidden]}))
                self.assertEqual(c_att, 403, f"Expected 403 attaching {forbidden}")

            # Symlink / junction escape rejected
            link_path = self.tmp / "escape_link.txt"
            try:
                os.symlink(outside / "secret.txt", link_path)
                c_sym, _ = asyncio.run(_asgi(app, "GET", "/api/fs/read?path=escape_link.txt"))
                self.assertEqual(c_sym, 403)
            except OSError:
                # Windows unprivileged NTFS junction escape test + selective symlink mock
                junc_path = self.tmp / "escape_dir"
                subprocess.run(["cmd", "/c", "mklink", "/J", str(junc_path), str(outside)], capture_output=True)
                if junc_path.exists():
                    try:
                        c_junc, _ = asyncio.run(_asgi(app, "GET", "/api/fs/read?path=escape_dir/secret.txt"))
                        self.assertEqual(c_junc, 403)
                    finally:
                        junc_path.rmdir()
                orig_resolve = Path.resolve
                orig_is_symlink = Path.is_symlink

                def _fake_resolve(p_self, strict=False):
                    if p_self.name == "escape_link.txt":
                        return (outside / "secret.txt").resolve()
                    return orig_resolve(p_self, strict=strict)

                def _fake_is_sym(p_self):
                    if p_self.name == "escape_link.txt":
                        return True
                    return orig_is_symlink(p_self)

                with mock.patch.object(Path, "is_symlink", _fake_is_sym), mock.patch.object(Path, "resolve", _fake_resolve):
                    c_sym, _ = asyncio.run(_asgi(app, "GET", "/api/fs/read?path=escape_link.txt"))
                    self.assertEqual(c_sym, 403)
        finally:
            sandbox._rmtree_win(outside)

    def test_07_page_refresh_mid_run_restores_state(self) -> None:
        store1 = session_store.SessionStore(str(self.tmp))
        store1.attach_context(["app.py"])
        with store1._lock:
            store1._state["brain"]["stage"] = "Dispatch"
            store1._state["run_state"] = "Running"
            store1._state["agents"][0]["status"] = "running"
            store1._state["agents"][0]["subtask"] = "Mid-flight work"
            store1._persist()

        # Simulate reload / new SessionStore reading persisted session.json
        store2 = session_store.SessionStore(str(self.tmp))
        app2 = ui_server.create_app(str(self.tmp), store=store2)
        c_st, state2 = asyncio.run(_asgi(app2, "GET", "/api/state"))
        self.assertEqual(c_st, 200)
        self.assertEqual(state2["brain"]["stage"], "Dispatch")
        self.assertEqual(state2["brain"]["context_files"][0]["path"], "app.py")
        self.assertEqual(state2["agents"][0]["subtask"], "Mid-flight work")
        self.assertEqual(state2["agents"][0]["status"], "stopped")
        self.assertIn("restart", state2["agents"][0]["verify_error"].lower())

    def test_08_brain_link_fallback_handoff_failure_and_resend(self) -> None:
        with mock.patch.dict(os.environ, {"ORCH_FAKE_LINK": "fail", "ORCH_FAKE_HANDOFF": "fail"}):
            store = session_store.SessionStore(str(self.tmp))
            app = ui_server.create_app(str(self.tmp), store=store)

            # Link failure falls back to Standalone with visible system banner
            c_cfg, cfg_st = asyncio.run(_asgi(app, "POST", "/api/brain/config", {"mode": "auto"}))
            self.assertEqual(c_cfg, 200)
            self.assertFalse(cfg_st["brain"]["link"]["available"])
            self.assertTrue(any(m.get("kind") == "banner" for m in cfg_st["brain"]["messages"]))

            # Handoff failure exposes error + copyable summary
            c_ho, ho_res = asyncio.run(_asgi(app, "POST", "/api/brain/config", {"action": "handoff"}))
            self.assertEqual(c_ho, 200)
            self.assertFalse(ho_res["ok"])
            self.assertTrue(ho_res.get("copyable_summary"))

        # Brain review failure surfaces error and recovers cleanly on Resend
        with mock.patch.dict(os.environ, {"ORCH_FAKE_BRAIN_FAIL": "1"}):
            store2 = session_store.SessionStore(str(self.tmp))
            app2 = ui_server.create_app(str(self.tmp), store=store2)
            asyncio.run(_asgi(app2, "POST", "/api/task", {"prompt": "Update app.py carefully"}))
            _wait_until(store2, lambda s: s["run_state"] == "Planning" and s["brain"]["plan"])
            asyncio.run(_asgi(app2, "POST", "/api/plan/approve", {}))
            st_err = _wait_until(store2, lambda s: bool(s["brain"]["review_error"]))
            self.assertIn("Review failed", st_err["brain"]["review_status"])

        with mock.patch.dict(os.environ, {"ORCH_FAKE_BRAIN_FAIL": "0"}):
            c_rs, _ = asyncio.run(_asgi(app2, "POST", "/api/brain/resend", {}))
            self.assertEqual(c_rs, 202)
            st_ok = _wait_until(store2, lambda s: s["run_state"] == "Done" and s["brain"]["stage"] == "Final")
            self.assertEqual(st_ok["brain"]["review_status"], "Final ready")

    def test_09_overlap_fixes_rename_scope_auto_retry_and_ask_brain(self) -> None:
        store = session_store.SessionStore(str(self.tmp))
        app = ui_server.create_app(str(self.tmp), store=store)

        # Rename & scope editing + Host rejection check
        c_host, _ = asyncio.run(_asgi(app, "GET", "/api/state", headers={"Host": "evil.example:7860"}))
        self.assertEqual(c_host, 403)

        c_ren, ren_res = asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/rename", {"name": "Builder"}))
        self.assertEqual(c_ren, 200)
        self.assertEqual(ren_res["agent"]["name"], "Builder")

        c_sc, sc_res = asyncio.run(_asgi(app, "POST", "/api/agent/agent-1/scope", {"target_files": ["app.py"]}))
        self.assertEqual(c_sc, 200)
        self.assertEqual(sc_res["agent"]["target_files"], ["app.py"])

        # Plan overlap fix ("sequence" and "merge")
        with store._lock:
            store._state["brain"]["active_prompt"] = "Edit shared"
            store._state["brain"]["plan"] = {
                "approved": False,
                "rows": [
                    {"id": "agent-1", "title": "A", "role": "Core", "agent_id": "agent-1", "model": "Auto", "subtask": "A", "target_files": ["shared.py"], "verify_cmd": "", "depends_on": []},
                    {"id": "agent-2", "title": "B", "role": "Impl", "agent_id": "agent-2", "model": "Auto", "subtask": "B", "target_files": ["shared.py"], "verify_cmd": "", "depends_on": []},
                ],
            }
        c_seq, seq_st = asyncio.run(_asgi(app, "POST", "/api/plan/fix-overlap", {"kind": "sequence", "agent_a": "agent-1", "agent_b": "agent-2"}))
        self.assertEqual(c_seq, 200)
        self.assertIn("agent-1", seq_st["brain"]["plan"]["rows"][1]["depends_on"])

        c_mrg, mrg_st = asyncio.run(_asgi(app, "POST", "/api/plan/fix-overlap", {"kind": "merge", "agent_a": "agent-1", "agent_b": "agent-2"}))
        self.assertEqual(c_mrg, 200)
        self.assertEqual(len(mrg_st["brain"]["plan"]["rows"]), 1)

        # Ask Brain conflict resolution + verify (A verifies A_VAL, B verifies B_VAL, Brain combines both -> integrated verifies both)
        with store._lock:
            store._state["brain"]["plan"] = {
                "approved": False,
                "rows": [
                    {"id": "agent-1", "title": "A", "role": "Core", "agent_id": "agent-1", "model": "Auto", "subtask": "[FAKE_WRITE=shared.py:A_VAL = 1] A", "target_files": ["shared.py"], "verify_cmd": "python -c \"import shared; assert shared.A_VAL == 1\"", "depends_on": []},
                    {"id": "agent-2", "title": "B", "role": "Impl", "agent_id": "agent-2", "model": "Auto", "subtask": "[FAKE_WRITE=shared.py:B_VAL = 2] B", "target_files": ["shared.py"], "verify_cmd": "python -c \"import shared; assert shared.B_VAL == 2\"", "depends_on": []},
                ],
            }
        asyncio.run(_asgi(app, "POST", "/api/verify/approve", {"command": "python -c \"import shared; assert shared.A_VAL == 1\""}))
        asyncio.run(_asgi(app, "POST", "/api/verify/approve", {"command": "python -c \"import shared; assert shared.B_VAL == 2\""}))
        c_apv9, _ = asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
        self.assertEqual(c_apv9, 202)
        _wait_until(store, lambda s: s["comp_result"] is not None and s["brain"]["stage"] == "Final")
        c_br, br_st = asyncio.run(_asgi(app, "POST", "/api/comp/resolve", {"path": "shared.py", "choice": "brain"}))
        self.assertEqual(c_br, 200, f"resolve failed: {br_st}; comp={store.get_state().get('comp_result')}; agents={[(a['id'], a['status'], a.get('verify_error')) for a in store.get_state().get('agents', [])]}")
        self.assertEqual(br_st["comp_result"]["overall"], "PASS")
        self.assertEqual(br_st["run_state"], "Done")

        # Cannot remove last remaining agent
        asyncio.run(_asgi(app, "DELETE", "/api/agents/agent-3"))
        asyncio.run(_asgi(app, "DELETE", "/api/agents/agent-2"))
        c_last, _ = asyncio.run(_asgi(app, "DELETE", "/api/agents/agent-1"))
        self.assertEqual(c_last, 400)

        # Auto-retry honors max_retries cap (stops retrying after 2 retries)
        with store._lock:
            store._state["auto_retry"] = True
            store._state["max_retries"] = 1
            store._state["brain"]["plan"] = {
                "approved": False,
                "rows": [
                    {"id": "agent-1", "title": "Failing", "role": "Core", "agent_id": "agent-1", "model": "Auto", "subtask": "[FAKE_FAIL] fail", "target_files": ["app.py"], "verify_cmd": "", "depends_on": []},
                ],
            }
        asyncio.run(_asgi(app, "POST", "/api/plan/approve", {}))
        st_cap = _wait_until(store, lambda s: s["run_state"] == "Needs attention" and s["brain"]["stage"] == "Final" and s["retry_counts"].get("agent-1", 0) >= 1)
        self.assertEqual(st_cap["retry_counts"].get("agent-1"), 1)
        _wait_until(store, lambda s: s["run_state"] in ("Idle", "Done", "Needs attention", "Error") and all(a.get("status") != "running" for a in s["agents"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)

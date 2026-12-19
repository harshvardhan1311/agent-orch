"""Phase 1 Safety tests: unified redaction, verify_cmd allow-list, safe apply_output, PID tracking, lock, restricted env."""

import asyncio
import hashlib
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

import brain_adapter
import comp_engine
import redact
import runner
import safety
import sandbox
import session_store
import ui_server


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace")


def _asgi(app, method: str, path: str, payload: dict | None = None):
    body = json.dumps(payload).encode("utf-8") if payload is not None else b""
    headers = [(b"host", b"127.0.0.1:7860")]
    if method.upper() in ("POST", "DELETE", "PUT", "PATCH"):
        headers.append((b"origin", b"http://127.0.0.1:7860"))
        tok = getattr(getattr(app, "state", None), "orch_token", "")
        if tok:
            headers.append((b"x-orch-token", tok.encode("ascii")))
    if body:
        headers.append((b"content-type", b"application/json"))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "method": method, "path": path, "query_string": b"", "headers": headers}
    sent = []
    done = False

    async def receive():
        nonlocal done
        if done:
            return {"type": "http.request", "body": b"", "more_body": False}
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        sent.append(msg)

    asyncio.run(app(scope, receive, send))
    status = next((m["status"] for m in sent if m["type"] == "http.response.start"), 500)
    raw = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8", "replace")
    return status, json.loads(raw) if raw else {}


@pytest.mark.unit
class Phase1SafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self.tmp = Path(tempfile.mkdtemp(prefix="orch_p1_"))

    def tearDown(self) -> None:
        safety.release_server_lock(self.tmp)
        sandbox.cleanup_orphaned_worktrees(self.tmp)
        sandbox._rmtree_win(self.tmp)
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def test_1a_redaction_every_pattern_every_sink(self) -> None:
        secrets = {
            "google": "AIzaSyD-TestSecretKeyValue1234567890",
            "openai": "sk-proj-TestSecretKeyValue1234567890",
            "nv": "nvapi-TestSecretKeyValue1234567890",
            "bearer": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig123",
            "ghp": "ghp_1234567890abcdefABCDEF1234567890ab",
            "ghpat": "github_pat_1234567890abcdef_1234567890abcdef",
            "akia": "AKIAIOSFODNN7EXAMPLE",
            "asia": "ASIAIOSFODNN7EXAMPLE",
            "assign_key": "MY_API_KEY=supersecretkeyvalue",
            "assign_tok": "SERVICE_TOKEN=tok_secret_value_123",
            "assign_pw": "DB_PASSWORD=p@ssw0rd_secret_value",
            "assign_sec": "CLIENT_SECRET=client_secret_999",
            "csrf": "csrf-live-token-xyz-999888",
            "pem": "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEAtest\n-----END RSA PRIVATE KEY-----",
        }
        raw_blob = "\n".join(secrets.values())

        with mock.patch.dict(os.environ, {"ORCH_FAKE": "1", "ORCH_FAKE_DELAY": "0.02", "ANTIGRAVITY_CSRF_TOKEN": secrets["csrf"]}):
            # Unit redaction check
            scrubbed = redact.redact_secrets(raw_blob)
            for label, val in secrets.items():
                if label.startswith("assign_"):
                    secret_part = val.split("=", 1)[1]
                    self.assertNotIn(secret_part, scrubbed, label)
                else:
                    self.assertNotIn(val, scrubbed, label)
            self.assertNotIn("MIIEowIBAAKCAQEAtest", scrubbed)

            # End-to-end sink check across worker log, SSE, session.json, diff, comp_result, comp_report, handoff
            _git(["init"], self.tmp)
            _git(["config", "user.name", "Test"], self.tmp)
            _git(["config", "user.email", "test@local"], self.tmp)
            (self.tmp / "app.py").write_text("X = 1\n", encoding="utf-8")
            _git(["add", "."], self.tmp)
            _git(["commit", "-m", "init"], self.tmp)

            sse_events: list[tuple[str, str]] = []
            store = session_store.SessionStore(str(self.tmp))
            try:
                def spy_worker(task_spec, cwd, tier="fast", target_files=None, verify_cmd="", task_id=None, model_override=None, log_callback=None, cancel_event=None, skip_verify=False, log_root=None, approved_verify_cmds=None, run_id="", agent_id=""):
                    lp = Path(log_root or cwd) / ".agent-orch" / "logs" / f"{task_id}.log"
                    lp.parent.mkdir(parents=True, exist_ok=True)
                    msg = redact.redact_secrets(raw_blob + "\n")
                    lp.write_text(msg, encoding="utf-8")
                    if log_callback:
                        log_callback(raw_blob + "\n")  # Simulate raw unredacted chunk passed into callback
                    (Path(cwd) / "app.py").write_text(f"VAL = '{secrets['ghp']}'\n", encoding="utf-8")
                    return {
                        "task_id": task_id,
                        "tier": tier,
                        "model_used": "fake/m",
                        "status": "fail",
                        "duration_sec": 0.1,
                        "files_changed": ["app.py"],
                        "out_of_scope_files": [],
                        "diff_stat": f"app.py | {secrets['akia']}",
                        "diff_preview": raw_blob,
                        "verify_exit_code": 1,
                        "verify_error_tail": raw_blob,
                        "log_path": str(lp),
                    }

                orig_emit = store._emit
                def capture_emit(ev, payload):
                    sse_events.append((ev, json.dumps(payload)))
                    orig_emit(ev, payload)
                store._emit = capture_emit

                with mock.patch.object(runner, "run_worker", side_effect=spy_worker):
                    with store._lock:
                        store._state["brain"]["active_prompt"] = f"Fix bug with {secrets['openai']}"
                        store._state["brain"]["plan"] = {
                            "approved": False,
                            "rows": [{"id": "agent-1", "title": "Core", "role": "Core", "agent_id": "agent-1", "model": "Auto", "subtask": "Edit app.py", "target_files": ["app.py"], "verify_cmd": "", "depends_on": []}],
                        }
                    store.approve_plan()
                    st = store.wait_for(
                        lambda s: s["brain"]["stage"] == "Final" and s["run_state"] in ("Done", "Error", "Needs attention"),
                        timeout=15.0,
                    )

                handoff = brain_adapter.AntigravityBrainAdapter(brain_adapter.StandaloneBrainAdapter()).handoff_conversation(
                    "t", {"cwd": str(self.tmp), "prompt": secrets["google"], "comp_report": st["comp_report"]}
                )
                serialized_sinks = "\n".join([
                    store._state_file().read_text(encoding="utf-8"),
                    json.dumps(sse_events),
                    json.dumps(st["comp_result"]),
                    json.dumps(st["comp_report"]),
                    store.read_full_log("agent-1"),
                    handoff["copyable_summary"],
                ])
                for label, val in secrets.items():
                    chk = val.split("=", 1)[1] if label.startswith("assign_") else ("MIIEowIBAAKCAQEAtest" if label == "pem" else val)
                    self.assertNotIn(chk, serialized_sinks, f"Secret leaked in sinks: {label}")
            finally:
                store.close()

    def test_1b_verify_cmd_allowlist_and_metachar_rejection(self) -> None:
        # Injected shell metacharacters MUST be blocked and NEVER executed
        victim = self.tmp / "pwned_marker.txt"
        cmd_inj = f"python -m unittest & type nul > {victim}"
        chk = safety.check_verify_command(cmd_inj)
        self.assertTrue(chk["needs_approval"])
        self.assertTrue(chk["has_metachars"])

        v_code, v_err = safety.run_safe_verify(cmd_inj, self.tmp)
        self.assertNotEqual(v_code, 0)
        self.assertIn("needs your approval", v_err)
        self.assertFalse(victim.exists())

        # Custom unapproved command blocked in approve_plan & run_worker
        _git(["init"], self.tmp)
        store = session_store.SessionStore(str(self.tmp))
        try:
            with store._lock:
                store._state["brain"]["plan"] = {
                    "approved": False,
                    "rows": [{"id": "agent-1", "title": "Core", "role": "Core", "agent_id": "agent-1", "model": "Auto", "subtask": "Check", "target_files": ["app.py"], "verify_cmd": "echo evil", "depends_on": []}],
                }
            with self.assertRaises(ValueError) as ctx:
                store.approve_plan()
            self.assertIn("needs your approval", str(ctx.exception))

            # Allow-listed commands run via shell=False with quoted Windows python path
            (self.tmp / "ok.py").write_text("X = 1\n", encoding="utf-8")
            c_ok = f'"{sys.executable}" -m py_compile ok.py'
            rc, out = safety.run_safe_verify(c_ok, self.tmp)
            self.assertEqual(rc, 0, out)

            # Approving a safe custom command once per project unlocks run
            custom = f'"{sys.executable}" -c "print(123)"'
            self.assertTrue(safety.check_verify_command(custom)["needs_approval"])
            store.approve_verify_command(custom)
            rc2, out2 = safety.run_safe_verify(custom, self.tmp, approved_cmds=store.get_state()["approved_verify_cmds"])
            self.assertEqual(rc2, 0, out2)
            self.assertIn("123", out2)
        finally:
            store.close()

    def test_1c_apply_gates_dirty_overwrite_backup_and_line_endings(self) -> None:
        (self.tmp / "crlf.txt").write_bytes(b"a\r\nb\r\n")
        (self.tmp / "lf.txt").write_bytes(b"x\ny\n")
        store = session_store.SessionStore(str(self.tmp))
        try:
            with store._lock:
                store._run_base_manifest = {"crlf.txt": b"a\r\nb\r\n", "lf.txt": b"x\ny\n"}
                store._state["run_base_hashes"] = {
                    "crlf.txt": hashlib.sha256(b"a\r\nb\r\n").hexdigest(),
                    "lf.txt": hashlib.sha256(b"x\ny\n").hexdigest(),
                }
                store._state["comp_mode"] = "split"
                store._state["comp_result"] = {
                    "mode": "split",
                    "overall": "FAIL",
                    "integrated_verify_passed": False,
                    "conflicts": [],
                    "staged_files": [
                        {"path": "crlf.txt", "content": "a\nb\nc\n", "deleted": False, "size": 6},
                        {"path": "lf.txt", "content": "x\ny\nz\n", "deleted": False, "size": 6},
                    ],
                }

            # 1. Refuses FAIL unless force_failed=True
            app = ui_server.create_app(str(self.tmp), store=store)
            st, body = _asgi(app, "POST", "/api/output/apply", {"confirmed": True})
            self.assertEqual(st, 409)
            self.assertEqual(body["code"], "verify_failed")

            # 2. Simulate user editing crlf.txt after snapshot -> requires overwrite confirmation
            (self.tmp / "crlf.txt").write_bytes(b"a\r\nuser_edit\r\n")
            st2, body2 = _asgi(app, "POST", "/api/output/apply", {"confirmed": True, "force_failed": True})
            self.assertEqual(st2, 409)
            self.assertEqual(body2["code"], "dirty_targets")
            self.assertEqual([m["path"] for m in body2["modified_files"]], ["crlf.txt"])

            # 3. Confirmed + force_failed + per-file overwrite succeeds, creates backup, preserves CRLF vs LF
            st3, body3 = _asgi(
                app,
                "POST",
                "/api/output/apply",
                {"confirmed": True, "force_failed": True, "overwrite_files": ["crlf.txt"]},
            )
            self.assertEqual(st3, 200)
            bak_dir = Path(self.tmp / body3["backup_dir"])
            self.assertTrue((bak_dir / "crlf.txt").is_file())
            self.assertEqual((bak_dir / "crlf.txt").read_bytes(), b"a\r\nuser_edit\r\n")
            self.assertEqual((self.tmp / "crlf.txt").read_bytes(), b"a\r\nb\r\nc\r\n")
            self.assertEqual((self.tmp / "lf.txt").read_bytes(), b"x\ny\nz\n")
        finally:
            store.close()

    def test_1d_pid_registry_stale_kill_and_job_object(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            safety.attach_to_job(child)
            safety.register_pid(self.tmp, child, task_id="t1", agent_id="agent-1", run_id="r1")
            pid_file = self.tmp / ".orch" / "pids.json"
            self.assertTrue(pid_file.is_file())
            data = json.loads(pid_file.read_text(encoding="utf-8"))
            self.assertEqual(data[0]["pid"], child.pid)

            # Startup cleanup kills matching PID
            killed = safety.kill_stale_pids(self.tmp)
            self.assertIn(child.pid, killed)
            child.wait(timeout=4)
            self.assertFalse(pid_file.is_file())

            # Mismatched create_time must NOT kill an unrelated live process
            child2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
            try:
                pid_file.parent.mkdir(parents=True, exist_ok=True)
                pid_file.write_text(json.dumps([{"pid": child2.pid, "create_time": 123456, "cmd_hash": "wrong", "exe": "python"}]), encoding="utf-8")
                killed2 = safety.kill_stale_pids(self.tmp)
                self.assertEqual(killed2, [])
                self.assertIsNone(child2.poll())
            finally:
                safety.kill_proc_tree(child2)
        finally:
            if child.poll() is None:
                safety.kill_proc_tree(child)

    def test_1e_instance_lock_blocks_second_server_and_worktree_cleanup(self) -> None:
        _git(["init"], self.tmp)
        _git(["config", "user.name", "Test"], self.tmp)
        _git(["config", "user.email", "test@local"], self.tmp)
        (self.tmp / "a.py").write_text("X = 1\n", encoding="utf-8")
        _git(["add", "."], self.tmp)
        _git(["commit", "-m", "init"], self.tmp)

        wt = self.tmp / ".orch" / "work" / "run1" / "agent-1"
        wt.parent.mkdir(parents=True, exist_ok=True)
        _git(["worktree", "add", "-B", "orch/run1/agent-1", str(wt), "HEAD"], self.tmp)
        self.assertTrue(wt.is_dir())

        # Unheld lock -> cleanup with require_lock=True refuses to delete worktrees
        sandbox.cleanup_orphaned_worktrees(self.tmp, require_lock=True)
        self.assertTrue(wt.is_dir())

        # Spawn another live Python process that owns server.lock
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys, time; import safety; safety.acquire_server_lock(sys.argv[1], 7899); time.sleep(10)",
                str(self.tmp),
            ],
            cwd=str(Path(__file__).resolve().parent.parent),
        )
        try:
            for _ in range(40):
                if safety.is_locked_by_other(self.tmp):
                    break
                time.sleep(0.05)
            self.assertIsNotNone(safety.is_locked_by_other(self.tmp))
            with self.assertRaises(RuntimeError) as ctx:
                safety.acquire_server_lock(self.tmp, port=7860)
            self.assertIn("already running", str(ctx.exception))
            # cleanup_orphaned_worktrees must refuse while locked by another PID
            sandbox.cleanup_orphaned_worktrees(self.tmp, require_lock=False)
            self.assertTrue(wt.is_dir())
        finally:
            safety.kill_proc_tree(holder)
            safety.release_server_lock(self.tmp)
            sandbox.cleanup_orphaned_worktrees(self.tmp, require_lock=False)
            self.assertFalse(wt.is_dir())

    def test_1f_restricted_opencode_env(self) -> None:
        cfg = {"env_passthrough": ["OPENAI_API_KEY", "CUSTOM_PROVIDER_KEY"]}
        with mock.patch.dict(
            os.environ,
            {
                "PATH": os.environ.get("PATH", ""),
                "ANTIGRAVITY_CSRF_TOKEN": "secret-csrf",
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:9999",
                "RANDOM_HOST_SECRET": "do-not-leak",
                "OPENCODE_MODEL": "fast",
                "OPENAI_API_KEY": "sk-allowed",
                "CUSTOM_PROVIDER_KEY": "cust-allowed",
            },
            clear=True,
        ):
            env = safety.restricted_opencode_env(cfg)
            self.assertNotIn("ANTIGRAVITY_CSRF_TOKEN", env)
            self.assertNotIn("ANTIGRAVITY_LS_ADDRESS", env)
            self.assertNotIn("RANDOM_HOST_SECRET", env)
            self.assertEqual(env.get("OPENCODE_MODEL"), "fast")
            self.assertEqual(env.get("OPENAI_API_KEY"), "sk-allowed")
            self.assertEqual(env.get("CUSTOM_PROVIDER_KEY"), "cust-allowed")


if __name__ == "__main__":
    unittest.main(verbosity=2)

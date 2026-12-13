"""Headless Chrome CDP interactive click & keyboard test suite (ORCH_FAKE=1). Fails on any console error."""

import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import sandbox
import session_store
import ui_server

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]


def _find_browser() -> str:
    for c in CHROME_CANDIDATES:
        if Path(c).is_file():
            return c
    raise RuntimeError("Chrome/Edge binary not found for CDP click tests")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _CDP:
    def __init__(self, ws_url: str) -> None:
        rest = ws_url.replace("ws://", "", 1)
        host_port, path = rest.split("/", 1)
        host, port = host_port.split(":")
        self.sock = socket.create_connection((host, int(port)), timeout=15)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET /{path} HTTP/1.1\r\n"
            f"Host: {host_port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake failed")
            buf += chunk
        self._extra = buf.split(b"\r\n\r\n", 1)[1]
        self._seq = 0
        self.events: list[dict] = []

    def _recv_exact(self, n: int) -> bytes:
        while len(self._extra) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("WebSocket closed")
            self._extra += chunk
        out, self._extra = self._extra[:n], self._extra[n:]
        return out

    def _recv_frame(self) -> tuple[int, bytes]:
        import struct

        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if b2 & 0x80:
                mask = self._recv_exact(4)
                raw = bytearray(self._recv_exact(length))
                for i in range(length):
                    raw[i] ^= mask[i % 4]
                payload = bytes(raw)
            else:
                payload = self._recv_exact(length)
            if opcode == 0x9:
                self._send_frame(payload, opcode=0xA)
                continue
            return opcode, payload

    def _send_frame(self, data: bytes, opcode: int = 0x1) -> None:
        import struct

        mask = os.urandom(4)
        header = bytearray([0x80 | opcode])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.extend([0x80 | 126, *struct.pack("!H", n)])
        else:
            header.extend([0x80 | 127, *struct.pack("!Q", n)])
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def send(self, method: str, params: dict | None = None) -> dict:
        self._seq += 1
        mid = self._seq
        self._send_frame(json.dumps({"id": mid, "method": method, "params": params or {}}).encode("utf-8"))
        while True:
            _, payload = self._recv_frame()
            msg = json.loads(payload.decode("utf-8"))
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP error on {method}: {msg['error']}")
                return msg.get("result") or {}
            self.events.append(msg)

    def eval_js(self, expr: str, await_promise: bool = True):
        res = self.send("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": await_promise})
        if "exceptionDetails" in res:
            raise AssertionError(f"JS exception evaluating {expr[:80]}: {res['exceptionDetails']}")
        return (res.get("result") or {}).get("value")

    def wait_js(self, expr: str, timeout: float = 8.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            v = self.eval_js(expr)
            if v:
                return v
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for JS condition: {expr}")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class UIClickTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_before = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*")}
        self._old_env = {k: os.environ.get(k) for k in ("ORCH_FAKE", "ORCH_FAKE_DELAY", "ORCH_FAKE_HANDOFF", "ORCH_FAKE_BRAIN_FAIL")}
        os.environ["ORCH_FAKE"] = "1"
        os.environ["ORCH_FAKE_DELAY"] = "0.03"
        self.ws = Path(tempfile.mkdtemp(prefix="orch_click_ws_"))
        subprocess.run(["git", "init"], cwd=self.ws, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.name", "ClickTest"], cwd=self.ws, capture_output=True, check=True)
        subprocess.run(["git", "config", "user.email", "click@local"], cwd=self.ws, capture_output=True, check=True)
        (self.ws / "app.py").write_text("VAL = 1\n", encoding="utf-8")
        (self.ws / "notes.md").write_text("# Notes\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.ws, capture_output=True, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=self.ws, capture_output=True, check=True)

        self.store = session_store.SessionStore(str(self.ws))
        self.port = _free_port()
        app = ui_server.create_app(str(self.ws), store=self.store)
        import uvicorn

        cfg = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self.srv = uvicorn.Server(cfg)
        self.srv_thread = threading.Thread(target=self.srv.run, daemon=True)
        self.srv_thread.start()
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/api/state", timeout=1) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.08)

        self.ud = Path(tempfile.mkdtemp(prefix="orch_click_ud_"))
        self.cdp_port = _free_port()
        self.proc = subprocess.Popen(
            [
                _find_browser(),
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                f"--remote-debugging-port={self.cdp_port}",
                f"--user-data-dir={self.ud}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        targets = None
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.cdp_port}/json/list", timeout=1) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                    if targets:
                        break
            except Exception:
                time.sleep(0.1)
        page = next((t for t in (targets or []) if t.get("type") == "page"), targets[0])
        self.cdp = _CDP(page["webSocketDebuggerUrl"])
        self.cdp.send("Page.enable")
        self.cdp.send("Runtime.enable")

    def tearDown(self) -> None:
        try:
            self.cdp.close()
        except Exception:
            pass
        try:
            self.proc.kill()
            self.proc.wait(timeout=3)
        except Exception:
            pass
        try:
            self.srv.should_exit = True
            self.srv_thread.join(timeout=3)
        except Exception:
            pass
        try:
            self.store.close()
        except Exception:
            pass
        sandbox.cleanup_orphaned_worktrees(self.ws)
        sandbox._rmtree_win(self.ws)
        sandbox._rmtree_win(self.ud)
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        leaked = {p.name for p in Path(tempfile.gettempdir()).glob("orch_*") if p.name not in self._temp_before}
        self.assertEqual(leaked, set(), f"Leaked temp dirs: {sorted(leaked)}")

    def _assert_no_console_errors(self) -> None:
        bad = []
        for ev in self.cdp.events:
            m = ev.get("method")
            p = ev.get("params") or {}
            if m == "Runtime.exceptionThrown":
                bad.append(f"JS exception: {p.get('exceptionDetails')}")
            elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
                bad.append(f"Console error: {p.get('args')}")
        self.assertEqual(bad, [], "Browser reported console/JS errors:\n" + "\n".join(bad))

    def test_interactive_ui_flows(self) -> None:
        self.cdp.send("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
        self.cdp.send("Page.navigate", {"url": f"http://127.0.0.1:{self.port}/"})
        self.cdp.wait_js("document.body && document.body.dataset.hydrated === 'live'")

        # 1. Open and close #dir-modal
        self.cdp.eval_js("(() => { const s = document.getElementById('project-select'); s.value='__add__'; s.dispatchEvent(new Event('change')); })()")
        self.cdp.wait_js("!document.getElementById('dir-modal').hidden")
        self.cdp.eval_js("document.getElementById('dir-close-btn').click()")
        self.cdp.wait_js("document.getElementById('dir-modal').hidden")

        # 2. Open and close #fs-picker-modal & select notes.md
        self.cdp.eval_js("document.getElementById('context-add-btn').click()")
        self.cdp.wait_js("!document.getElementById('fs-picker-modal').hidden && document.querySelectorAll('#fs-picker-modal input[type=checkbox]').length > 0")
        self.cdp.eval_js("""(() => {
          const rows = Array.from(document.querySelectorAll('#fs-picker-modal .fs-row'));
          const target = rows.find((r) => r.textContent.includes('notes.md'));
          if (target) target.querySelector('input[type=checkbox]').click();
          const btn = Array.from(document.querySelectorAll('#fs-picker-modal button')).find((b) => b.textContent.includes('Attach'));
          if (btn) btn.click();
        })()""")
        self.cdp.wait_js("document.getElementById('fs-picker-modal').hidden && document.getElementById('context-chips').textContent.includes('notes.md')")

        # 3. @ autocomplete with keyboard
        self.cdp.eval_js("""(() => {
          const el = document.getElementById('brain-input');
          el.focus();
          el.value = 'Check @app';
          el.setSelectionRange(el.value.length, el.value.length);
          el.dispatchEvent(new Event('input', { bubbles: true }));
        })()""")
        self.cdp.wait_js("!document.getElementById('at-autocomplete').hidden && document.querySelectorAll('#at-autocomplete .at-item').length > 0")
        self.cdp.eval_js("document.getElementById('brain-input').dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }))")
        self.cdp.wait_js("document.getElementById('brain-input').value.includes('@app.py') && document.getElementById('context-chips').textContent.includes('app.py')")

        # 4. File drop + Clear attachments
        self.cdp.eval_js("""(() => {
          const dt = new DataTransfer();
          dt.items.add(new File(['drop file content'], 'dropped.txt', { type: 'text/plain' }));
          const pane = document.getElementById('pane-brain');
          pane.dispatchEvent(new DragEvent('drop', { dataTransfer: dt, bubbles: true, cancelable: true }));
        })()""")
        self.cdp.wait_js("document.getElementById('context-chips').textContent.includes('dropped.txt')")
        self.cdp.eval_js("document.getElementById('context-clear-btn').click()")
        self.cdp.wait_js("!document.getElementById('context-chips').textContent.includes('dropped.txt') && document.getElementById('context-clear-btn').hidden")

        # 5. Rename agent inline (wait for server persistence so rename agent.update completes before next step)
        self.cdp.eval_js("""(() => {
          const nm = document.querySelector('#slot-a1 .editable-name');
          nm.textContent = 'Architect';
          nm.dispatchEvent(new Event('blur'));
        })()""")
        self.cdp.wait_js("(async () => { const s = await (await fetch('/api/state')).json(); return s.agents[0]?.name === 'Architect'; })()")

        # 6. Remove agent + Undo toast + Add agent on empty slot
        self.cdp.eval_js("document.querySelector('#slot-a2 [aria-label^=\"Remove\"]').click()")
        self.cdp.wait_js("Boolean(document.querySelector('#toast-container [data-toast-undo=\"true\"]') && document.querySelector('#slot-a2 .ghost-card'))")
        self.cdp.eval_js("document.querySelector('#toast-container [data-toast-undo=\"true\"]').click()")
        self.cdp.wait_js("Boolean(document.querySelector('#slot-a2 .agent-empty') || document.querySelector('#slot-a2 .editable-name'))")
        self.cdp.eval_js("document.querySelector('#slot-a2 [aria-label^=\"Remove\"]').click()")
        self.cdp.wait_js("Boolean(document.querySelector('#slot-a2 .ghost-card button'))")
        self.cdp.eval_js("document.querySelector('#slot-a2 .ghost-card button').click()")
        self.cdp.wait_js("!document.querySelector('#slot-a2 .ghost-card')")

        # 7. Apply modal: Apply anyway (failed verify) + Overwrite dirty target
        with self.store._lock:
            self.store._state["run_state"] = "Error"
            self.store._state["run_id"] = "rclick01"
            self.store._state["comp_mode"] = "split"
            self.store._state["run_base_hashes"] = {"app.py": "0" * 64}  # Simulate working-tree change since snapshot
            self.store._state["comp_result"] = {
                "mode": "split",
                "overall": "FAIL",
                "summary": "Integrated verification failed (exit 1).",
                "staged_unverified": True,
                "integrated_verify_passed": False,
                "integrated_verify_code": 1,
                "conflicts": [],
                "rows": [],
                "staged_files": [{"path": "app.py", "content": "VAL = 999\n", "deleted": False, "size": 10, "verified": False}],
            }
            self.store._state["output"]["staged_unverified"] = True
            self.store._state["output"]["staged_files"] = [{"path": "app.py", "size": 10, "deleted": False, "verified": False}]
            self.store._state["output"]["apply_files"] = ["app.py"]
            self.store._state["output"]["applied"] = False
            self.store._persist()
        self.store._emit("comp.result", {"comp_result": self.store._state["comp_result"], "output_tab": "verdict"})
        self.store._emit("output.ready", {"output": self.store._state["output"], "run_state": "Error", "brain_stage": "Final"})
        self.store._emit_run_state()
        self.cdp.wait_js("!document.getElementById('out-apply-btn').hidden && document.getElementById('out-apply-btn').textContent.includes('unverified')")
        self.cdp.eval_js("document.getElementById('out-apply-btn').click()")
        self.cdp.wait_js("!document.getElementById('apply-modal').hidden && Boolean(document.getElementById('apply-force-failed-cb')) && document.querySelectorAll('.apply-overwrite-cb').length === 1")
        self.cdp.eval_js("""(() => {
          document.getElementById('apply-force-failed-cb').click();
          document.querySelector('.apply-overwrite-cb').click();
          document.getElementById('apply-confirm-btn').click();
        })()""")
        self.cdp.wait_js("document.getElementById('apply-modal').hidden && document.getElementById('out-apply-btn').textContent === 'Applied'")
        self.assertEqual((self.ws / "app.py").read_text(encoding="utf-8"), "VAL = 999\n")
        self.assertTrue((self.ws / ".orch" / "backup" / "rclick01" / "app.py").is_file())

        # 8. Resend after review failure
        with self.store._lock:
            self.store._state["comp_report"] = {"mode": "split", "overall": "PASS", "summary": "ok", "candidates": []}
            self.store._state["brain"]["active_prompt"] = "Finish app"
            self.store._state["brain"]["review_error"] = "Simulated failure"
            self.store._state["brain"]["review_status"] = "Review failed: Simulated failure"
            self.store._persist()
        self.store._emit_run_state()
        self.cdp.wait_js("!document.getElementById('brain-resend-btn').hidden")
        self.cdp.eval_js("document.getElementById('brain-resend-btn').click()")
        self.cdp.wait_js("document.getElementById('brain-resend-btn').hidden && document.getElementById('brain-status-text').textContent.includes('Final ready')")

        # 9. Handoff failure fallback modal
        os.environ["ORCH_FAKE_HANDOFF"] = "fail"
        self.cdp.eval_js("document.getElementById('brain-handoff-btn').click()")
        self.cdp.wait_js("!document.getElementById('handoff-modal').hidden && document.getElementById('handoff-summary-pre').textContent.includes('agent-orch')")
        self.cdp.eval_js("document.getElementById('handoff-dismiss-btn').click()")
        self.cdp.wait_js("document.getElementById('handoff-modal').hidden")

        # 10. <1100px Brain drawer + unread badge + close
        self.cdp.send("Emulation.setDeviceMetricsOverride", {"width": 1024, "height": 768, "deviceScaleFactor": 1, "mobile": False})
        time.sleep(0.15)
        self.store._add_message("brain", "Unread notification check", engine="Brain (model fake)")
        self.cdp.wait_js("!document.getElementById('brain-unread-badge').hidden && Number(document.getElementById('brain-unread-badge').textContent) >= 1")
        self.cdp.eval_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'b', ctrlKey: true, bubbles: true }))")
        self.cdp.wait_js("document.getElementById('pane-brain').classList.contains('is-drawer-open') && document.getElementById('brain-unread-badge').hidden")
        self.cdp.eval_js("document.getElementById('brain-drawer-close').click()")
        self.cdp.wait_js("!document.getElementById('pane-brain').classList.contains('is-drawer-open')")

        # 11. Second-tab banner makes project-select and task submit read-only
        with self.store._lock:
            self.store._state["run_state"] = "Running"
            self.store._state["controller_tab_id"] = "other-tab-id"
            self.store._persist()
        self.store._emit_run_state()
        self.cdp.wait_js("!document.getElementById('second-tab-banner').hidden && document.getElementById('project-select').disabled && document.getElementById('brain-send-btn').disabled")
        self.assertIn("controlled by another tab", self.cdp.eval_js("document.getElementById('second-tab-banner').textContent"))

        self._assert_no_console_errors()

    def test_optimizer_ui_flows(self) -> None:
        self.cdp.send("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
        self.cdp.send("Page.navigate", {"url": f"http://127.0.0.1:{self.port}/"})
        self.cdp.wait_js("document.body && document.body.dataset.hydrated === 'live'")

        # 1. Settings popover Optimizer mode toggle persists across page reload
        self.cdp.eval_js("document.getElementById('brain-settings-btn').click()")
        self.cdp.wait_js("!document.getElementById('brain-settings-popover').hidden")
        self.cdp.eval_js("document.getElementById('opt-mode-always').click()")
        self.cdp.wait_js("(async () => { const s = await (await fetch('/api/state')).json(); return s.optimizer_mode === 'always'; })()")
        self.cdp.send("Page.reload")
        self.cdp.wait_js("document.body && document.body.dataset.hydrated === 'live'")
        self.cdp.eval_js("document.getElementById('brain-settings-btn').click()")
        self.cdp.wait_js("!document.getElementById('brain-settings-popover').hidden && document.getElementById('opt-mode-always').classList.contains('is-active') && document.getElementById('opt-mode-always').getAttribute('aria-pressed') === 'true'")
        self.cdp.eval_js("document.getElementById('brain-settings-btn').click()")
        self.cdp.wait_js("document.getElementById('brain-settings-popover').hidden")

        # 2. Submit prompt -> Prompt optimizer card (collapsed) + Question chips
        self.cdp.eval_js("""(() => {
          const el = document.getElementById('brain-input');
          el.value = 'Add JSON parser support in app.py [FAKE_OPT_QUESTIONS]';
          document.getElementById('brain-send-btn').click();
        })()""")
        self.cdp.wait_js("Boolean(document.getElementById('brain-optimizer-card')) && !document.getElementById('brain-optimizer-questions').hidden && document.querySelectorAll('#brain-optimizer-questions .opt-q-chip').length >= 2")
        self.assertFalse(bool(self.cdp.eval_js("document.getElementById('brain-optimizer-card').open")))

        # 3. Expand & collapse card, switch Optimized | Original | Diff tabs
        self.cdp.eval_js("document.querySelector('#brain-optimizer-card > summary').click()")
        self.cdp.wait_js("Boolean(document.getElementById('brain-optimizer-card').open) && Boolean(document.getElementById('opt-preview-pre'))")
        self.cdp.eval_js("document.querySelector('#brain-optimizer-card > summary').click()")
        self.cdp.wait_js("!document.getElementById('brain-optimizer-card').open")
        self.cdp.eval_js("document.querySelector('#brain-optimizer-card > summary').click()")
        self.cdp.wait_js("Boolean(document.getElementById('brain-optimizer-card').open)")

        opt_txt = self.cdp.eval_js("document.getElementById('opt-preview-pre').textContent")
        self.assertIn("Acceptance criteria:", opt_txt)
        self.cdp.eval_js("document.getElementById('opt-tab-original').click()")
        orig_txt = self.cdp.eval_js("document.getElementById('opt-preview-pre').textContent")
        self.assertIn("Add JSON parser support in app.py", orig_txt)
        self.cdp.eval_js("document.getElementById('opt-tab-diff').click()")
        diff_txt = self.cdp.eval_js("document.getElementById('opt-preview-pre').textContent")
        self.assertTrue(len(diff_txt) > 0)
        self.cdp.eval_js("document.getElementById('opt-tab-optimized').click()")

        # 4. Answer a question chip -> Apply answers & plan -> Plan proposed
        self.cdp.eval_js("document.querySelector('#brain-optimizer-questions .opt-q-chip').click()")
        self.cdp.wait_js("document.querySelector('#brain-optimizer-questions .opt-q-chip').classList.contains('is-selected') && !document.getElementById('opt-submit-answers-btn').disabled")
        self.cdp.eval_js("document.getElementById('opt-submit-answers-btn').click()")
        self.cdp.wait_js("document.getElementById('brain-optimizer-questions').hidden && !document.getElementById('brain-plan-card').hidden")

        # 5. "Use original instead" re-plans from original
        self.cdp.wait_js("Boolean(document.getElementById('opt-use-orig-btn'))")
        self.cdp.eval_js("document.getElementById('opt-use-orig-btn').click()")
        self.cdp.wait_js("document.getElementById('brain-optimizer-card').textContent.includes('Skipped') && !document.getElementById('brain-plan-card').hidden")

        # 6. Second prompt -> "Proceed with assumptions" lists assumptions & proceeds
        self.cdp.eval_js("""(() => {
          const el = document.getElementById('brain-input');
          el.value = 'Update helpers in app.py [FAKE_OPT_QUESTIONS]';
          document.getElementById('brain-send-btn').click();
        })()""")
        self.cdp.wait_js("!document.getElementById('brain-optimizer-questions').hidden && Boolean(document.getElementById('opt-proceed-assumptions-btn'))")
        assump_note = self.cdp.eval_js("document.querySelector('#brain-optimizer-questions .opt-assumptions-note')?.textContent || ''")
        self.assertIn("Raise ValueError", assump_note)
        self.cdp.eval_js("document.getElementById('opt-proceed-assumptions-btn').click()")
        self.cdp.wait_js("document.getElementById('brain-optimizer-questions').hidden && !document.getElementById('brain-plan-card').hidden")

        self._assert_no_console_errors()


if __name__ == "__main__":
    unittest.main(verbosity=2)

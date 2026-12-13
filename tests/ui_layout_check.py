"""Headless Chrome CDP layout & overflow verification for agent-orch Mission Control."""

import base64
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]
VIEWPORTS = [(1920, 1080), (1440, 900), (1280, 720), (1024, 768)]


class CDPClient:
    """Minimal stdlib RFC-6455 WebSocket client for Chrome DevTools Protocol."""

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

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


CHECK_JS = r"""(() => {
  const errs = [];
  const drawerMode = window.innerWidth < 1100;
  const visiblePanes = drawerMode
    ? ['.pane-a2', '.pane-a1', '.pane-a3', '.pane-out']
    : ['.pane-a2', '.pane-a1', '.pane-a3', '.pane-out', '.pane-brain'];
  const rects = {};
  for (const sel of visiblePanes) {
    const el = document.querySelector(sel);
    if (!el) { errs.push(`Missing pane ${sel}`); continue; }
    const cs = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    if (cs.display === 'none' || cs.visibility === 'hidden' || r.width < 100 || r.height < 100) {
      errs.push(`Pane ${sel} not visible cleanly: ${JSON.stringify({display: cs.display, w: r.width, h: r.height})}`);
    }
    rects[sel] = r;
  }

  for (let i = 0; i < visiblePanes.length; i++) {
    for (let j = i + 1; j < visiblePanes.length; j++) {
      const a = rects[visiblePanes[i]], b = rects[visiblePanes[j]];
      if (!a || !b) continue;
      const sep = a.right <= b.left + 1 || b.right <= a.left + 1 || a.bottom <= b.top + 1 || b.bottom <= a.top + 1;
      if (!sep) errs.push(`Panes overlap: ${visiblePanes[i]} vs ${visiblePanes[j]}`);
    }
  }

  const ws = document.getElementById('workspace-grid');
  const wsRect = ws.getBoundingClientRect();
  const wsCs = getComputedStyle(ws);
  const wsInnerH = wsRect.height - parseFloat(wsCs.paddingTop) - parseFloat(wsCs.paddingBottom);
  const brainEl = document.querySelector('.pane-brain');
  const brainRect = brainEl ? brainEl.getBoundingClientRect() : null;
  if (!drawerMode) {
    if (!brainRect || Math.abs(brainRect.height - wsInnerH) > 2) {
      errs.push(`Brain pane height ${brainRect?.height} != workspace inner height ${wsInnerH}`);
    }
  } else {
    const drawerBtn = document.getElementById('brain-drawer-btn');
    if (!drawerBtn || getComputedStyle(drawerBtn).display === 'none') {
      errs.push('Drawer button hidden below 1100px');
    }
  }
  const threadH = document.getElementById('brain-scroll')?.getBoundingClientRect().height || 0;
  if (threadH < 120) errs.push(`Brain thread height ${threadH}px < 120px`);

  // Strictly one scroll region in agent cards (.agent-log), zero nested scrollbars on .pane-body / .agent-subtask
  for (const ab of document.querySelectorAll('.agent-pane .pane-body')) {
    if (ab.scrollHeight > ab.clientHeight + 3) {
      errs.push(`Agent pane body has unwanted scroll (${ab.scrollHeight} > ${ab.clientHeight})`);
    }
  }

  if (document.body.scrollHeight > window.innerHeight || document.documentElement.scrollHeight > window.innerHeight) {
    errs.push(`Page scrolls vertically: body=${document.body.scrollHeight} doc=${document.documentElement.scrollHeight} win=${window.innerHeight}`);
  }

  const inputs = document.querySelectorAll('input, textarea');
  if (inputs.length !== 1 || inputs[0].id !== 'brain-input') {
    errs.push(`Expected strictly 1 input/textarea (#brain-input), got ${inputs.length}`);
  }

  const hydrated = document.body.dataset.hydrated || '';
  if (!hydrated) errs.push('Page did not finish hydrating /api/state');
  if ((document.getElementById('project-select')?.options.length || 0) < 1) errs.push('Project selector empty');
  if ((document.getElementById('brain-messages')?.children.length || 0) < 1) errs.push('Brain messages empty');

  if (location.search.includes('demo=1')) {
    if (document.querySelectorAll('.agent-log').length !== 3) errs.push('Demo split missing 3 agent logs');
    if (!document.querySelector('.comp-table')) errs.push('Demo split missing comp verdict table');
    if (!document.querySelector('.attention-panel')) errs.push('Demo split missing Needs attention panel');
    if ((document.getElementById('comp-summary-text')?.textContent || '').includes('ATTN')) errs.push('Summary badge used forbidden ATTN abbreviation');
    if (document.querySelectorAll('#context-chips .ctx-chip').length < 1) errs.push('Demo split missing context chips');
    const toast = document.querySelector('#toast-container .toast');
    const undoBtn = document.querySelector('#toast-container [data-toast-undo="true"]');
    if (!toast || !undoBtn) errs.push('Demo split missing global Undo toast');
    const bStat = document.getElementById('brain-status-text')?.textContent || '';
    if (!bStat.includes('Brain reviewing')) errs.push(`Demo split missing Brain reviewing status (got "${bStat}")`);
    if (document.getElementById('run-state-text')?.textContent !== 'Needs attention') errs.push(`Expected amber Needs attention chip in demo=1, got "${document.getElementById('run-state-text')?.textContent}"`);
  }

  if (location.search.includes('demo=race')) {
    if (document.querySelectorAll('.race-card').length !== 3) errs.push('Demo race missing 3 candidate cards');
    if (!document.querySelector('.race-shared-task') || !document.querySelector('.race-why-line')) errs.push('Demo race missing shared task or why #1 line');
    if (document.getElementById('run-state-text')?.textContent === 'Comparing') errs.push('Demo race showed Comparing beside finished verdict');
    const applyBtn = document.getElementById('out-apply-btn');
    if (!applyBtn || applyBtn.hidden) errs.push('Demo race missing Apply to workspace button');
    const bStat = document.getElementById('brain-status-text')?.textContent || '';
    if (!bStat.includes('Brain reviewing')) errs.push(`Demo race missing Brain reviewing status (got "${bStat}")`);
  }

  if (location.search.includes('demo=final')) {
    if (document.getElementById('run-state-text')?.textContent !== 'Done') errs.push(`Demo final expected run chip Done, got "${document.getElementById('run-state-text')?.textContent}"`);
    const finTxt = document.getElementById('out-panel-final')?.textContent || '';
    if (!finTxt.includes('Final Output')) errs.push('Demo final missing populated Output > Final text');
    if (!document.querySelector('#brain-plan-card .plan-summary-row')) errs.push('Demo final expected collapsed approved plan summary');
  }

  if (location.search.includes('demo=reliability')) {
    if (document.getElementById('run-state-text')?.textContent !== 'Needs attention') errs.push(`Demo reliability expected Needs attention run chip, got "${document.getElementById('run-state-text')?.textContent}"`);
    if (!document.querySelector('.step-item.is-issues')) errs.push('Demo reliability missing amber Finished with issues stepper item');
    if (!document.querySelector('.plan-fallback-warn')) errs.push('Demo reliability missing planner fallback warning');
    const failBars = document.querySelectorAll('.agent-fail-bar');
    if (failBars.length < 2) errs.push(`Demo reliability expected >=2 agent failure bars, got ${failBars.length}`);
    const pageTxt = document.body.textContent || '';
    if (!pageTxt.includes('Retrying in')) errs.push('Demo reliability missing Retrying in countdown');
    if (!pageTxt.includes('Switch model now')) errs.push('Demo reliability missing Switch model now button');
    if (!pageTxt.includes('Retry from partial work')) errs.push('Demo reliability missing Retry from partial work button');
    if (!document.querySelector('.attempt-history-det')) errs.push('Demo reliability missing attempt history chip');
    if (!document.querySelector('.final-outcome-card')) errs.push('Demo reliability missing Final outcome summary card');
    if (!document.querySelector('.md-prose')) errs.push('Demo reliability missing rendered markdown prose');
  }

  if (location.search.includes('demo=optimizer_questions')) {
    const card = document.getElementById('brain-optimizer-card');
    if (!card) errs.push('Demo optimizer_questions missing #brain-optimizer-card');
    if (card && card.open) errs.push('Demo optimizer_questions expected collapsed card initially');
    const qWrap = document.getElementById('brain-optimizer-questions');
    if (!qWrap || qWrap.hidden || qWrap.querySelectorAll('.opt-q-chip').length < 2) errs.push('Demo optimizer_questions missing question chips');
    if (!document.getElementById('opt-proceed-assumptions-btn')) errs.push('Demo optimizer_questions missing Proceed with assumptions button');
  } else if (location.search.includes('demo=optimizer')) {
    const card = document.getElementById('brain-optimizer-card');
    if (!card) errs.push('Demo optimizer missing #brain-optimizer-card');
    if (card && card.open) errs.push('Demo optimizer expected collapsed card initially');
    if (!card?.textContent.includes('tok')) errs.push('Demo optimizer missing token estimate in card summary');
    if (!document.getElementById('opt-hint-mode-btn')) errs.push('Demo optimizer missing Suggested mode hint chip');
  }

  const isScrolledOut = (node, r) => {
    let cur = node.parentElement;
    while (cur && cur !== document.body) {
      const s = getComputedStyle(cur);
      const sr = cur.getBoundingClientRect();
      if (['auto', 'scroll'].includes(s.overflowY) && cur.scrollHeight > cur.clientHeight + 2) {
        if (r.bottom > sr.bottom + 1 || r.top < sr.top - 1) return true;
      }
      if (['auto', 'scroll'].includes(s.overflowX) && cur.scrollWidth > cur.clientWidth + 2) {
        if (r.right > sr.right + 1 || r.left < sr.left - 1) return true;
      }
      cur = cur.parentElement;
    }
    return false;
  };
  for (const btn of document.querySelectorAll('button')) {
    const cs = getComputedStyle(btn);
    if (btn.hidden || cs.display === 'none' || cs.visibility === 'hidden') continue;
    if (drawerMode && btn.closest('.pane-brain') && !btn.closest('.pane-brain.is-drawer-open')) continue;
    const r = btn.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    if (isScrolledOut(btn, r)) continue;
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2;
    const hit = document.elementFromPoint(cx, cy);
    if (!hit || (hit !== btn && !btn.contains(hit))) {
      errs.push(`Button overlapped at center (${btn.id || btn.textContent.trim()}): hit=${hit?.tagName}.${hit?.className}`);
    }
  }

  const hasScrollAncestor = (node) => {
    let cur = node;
    while (cur && cur !== document.body) {
      const s = getComputedStyle(cur);
      if (['auto', 'scroll'].includes(s.overflowX) || ['auto', 'scroll'].includes(s.overflowY)) return true;
      cur = cur.parentElement;
    }
    return false;
  };
  for (const el of document.querySelectorAll('h1,h2,h3,span,strong,button,select,a,td,th,li,p,div')) {
    const cs = getComputedStyle(el);
    if (el.hidden || cs.display === 'none' || cs.visibility === 'hidden') continue;
    if (el.clientWidth === 0 || el.clientHeight === 0) continue;
    if (el.scrollWidth > el.clientWidth + 2) {
      const ell = cs.textOverflow === 'ellipsis' && cs.overflowX !== 'visible';
      if (!ell && !hasScrollAncestor(el)) {
        errs.push(`Clipped without ellipsis/scroll: <${el.tagName} class="${el.className}"> sw=${el.scrollWidth} cw=${el.clientWidth}`);
      }
    }
  }
  return { errs, threadH, brainH: brainRect?.height, wsInnerH, bodyScroll: document.body.scrollHeight, winH: window.innerHeight };
})()"""


def find_browser() -> str:
    for c in CHROME_CANDIDATES:
        if Path(c).is_file():
            return c
    raise RuntimeError("No Chrome or Edge executable found for layout verification")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_ephemeral_server(project_dir: Path) -> tuple[str, object, Path]:
    import uvicorn
    sys.path.insert(0, str(project_dir))
    import ui_server

    clean_ws = Path(tempfile.mkdtemp(prefix="orch_ui_ws_"))
    (clean_ws / "app.py").write_text("def hello():\n    return 'ok'\n", encoding="utf-8")
    (clean_ws / "README.md").write_text("# Demo Workspace\n", encoding="utf-8")

    port = free_port()
    app = ui_server.create_app(str(clean_ws))
    cfg = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    srv = uvicorn.Server(cfg)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(40):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state", timeout=1) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.1)
    return f"http://127.0.0.1:{port}", srv, clean_ws


def run_checks(base_url: str | None = None, out_dir: Path | None = None) -> list[Path]:
    browser = find_browser()
    cdp_port = free_port()
    ud = Path(tempfile.mkdtemp(prefix="orch_cdp_"))
    root = Path(__file__).resolve().parent.parent
    save_dir = out_dir or (root / "docs" / "screenshots")
    save_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    ephemeral_srv = None
    clean_ws = None

    if not base_url:
        base_url, ephemeral_srv, clean_ws = _start_ephemeral_server(root)
    else:
        sys.path.insert(0, str(root))
    import sandbox

    proc = subprocess.Popen(
        [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={ud}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    cdp = None
    try:
        targets = None
        for _ in range(40):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                    if targets:
                        break
            except Exception:
                time.sleep(0.15)
        if not targets:
            raise RuntimeError("Chrome CDP endpoint did not start")

        page = next((t for t in targets if t.get("type") == "page"), targets[0])
        cdp = CDPClient(page["webSocketDebuggerUrl"])
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        cdp.send("Network.enable")

        modes = [
            ("empty", "/"),
            ("demo", "/?demo=1"),
            ("demo_race", "/?demo=race"),
            ("demo_final", "/?demo=final"),
            ("demo_final_race", "/?demo=final_race"),
            ("demo_optimizer", "/?demo=optimizer"),
            ("demo_optimizer_questions", "/?demo=optimizer_questions"),
            ("demo_reliability", "/?demo=reliability"),
        ]
        for mode, query in modes:
            for w, h in VIEWPORTS:
                cdp.events.clear()
                cdp.send("Emulation.setDeviceMetricsOverride", {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": False})
                cdp.send("Page.navigate", {"url": f"{base_url}{query}"})
                for _ in range(50):
                    hres = cdp.send("Runtime.evaluate", {"expression": "document.body ? (document.body.dataset.hydrated || '') : ''", "returnByValue": True})
                    if (hres.get("result") or {}).get("value"):
                        break
                    time.sleep(0.12)
                time.sleep(0.25)

                ev_errs = []
                req_map = {}
                for ev in cdp.events:
                    m = ev.get("method")
                    p = ev.get("params") or {}
                    if m == "Runtime.exceptionThrown":
                        ev_errs.append(f"JS exception: {p.get('exceptionDetails')}")
                    elif m == "Runtime.consoleAPICalled" and p.get("type") == "error":
                        ev_errs.append(f"Console error: {p.get('args')}")
                    elif m == "Network.requestWillBeSent":
                        req_map[p.get("requestId")] = (p.get("request") or {}).get("url")
                    elif m == "Network.responseReceived" and (p.get("response") or {}).get("status", 0) >= 400:
                        resp = p["response"]
                        ev_errs.append(f"HTTP {resp['status']} {resp.get('url')}")
                    elif m == "Network.loadingFailed":
                        err_txt = str(p.get("errorText") or "")
                        if "ERR_ABORTED" not in err_txt:
                            ev_errs.append(f"Network fail {req_map.get(p.get('requestId'))}: {err_txt}")

                res = cdp.send("Runtime.evaluate", {"expression": CHECK_JS, "returnByValue": True})
                val = (res.get("result") or {}).get("value") or {}
                errs = ev_errs + (val.get("errs") or [])
                if errs:
                    raise AssertionError(f"[{mode} {w}x{h}] Layout/runtime assertions failed:\n" + "\n".join(errs))

                shot = cdp.send("Page.captureScreenshot", {"format": "png"})
                png_path = save_dir / f"ui_{w}x{h}_{mode}.png"
                png_path.write_bytes(base64.b64decode(shot["data"]))
                saved.append(png_path)
                print(f"OK [{mode} {w}x{h}] threadH={val['threadH']:.1f}px brainH={(val.get('brainH') or 0):.1f}px bodyScroll={val['bodyScroll']}px")

                # Below 1100px: also verify opening Brain slide-over drawer cleanly (Ctrl+B / click)
                if w < 1100 and mode in ("demo", "demo_optimizer", "demo_optimizer_questions", "demo_reliability"):
                    cdp.send("Runtime.evaluate", {"expression": "document.getElementById('brain-drawer-btn').click()", "returnByValue": True})
                    time.sleep(0.3)
                    dres = cdp.send(
                        "Runtime.evaluate",
                        {
                            "expression": """(() => {
                              const p = document.getElementById('pane-brain');
                              const r = p.getBoundingClientRect();
                              const cl = document.getElementById('brain-drawer-close').getBoundingClientRect();
                              const errs = [];
                              const isScrolledOut = (node, br) => {
                                let cur = node.parentElement;
                                while (cur && cur !== document.body) {
                                  const s = getComputedStyle(cur);
                                  const sr = cur.getBoundingClientRect();
                                  if (['auto', 'scroll'].includes(s.overflowY) && cur.scrollHeight > cur.clientHeight + 2) {
                                    if (br.bottom > sr.bottom + 1 || br.top < sr.top - 1) return true;
                                  }
                                  if (['auto', 'scroll'].includes(s.overflowX) && cur.scrollWidth > cur.clientWidth + 2) {
                                    if (br.right > sr.right + 1 || br.left < sr.left - 1) return true;
                                  }
                                  cur = cur.parentElement;
                                }
                                return false;
                              };
                              const hasScrollAncestor = (node) => {
                                let cur = node;
                                while (cur && cur !== document.body) {
                                  const s = getComputedStyle(cur);
                                  if (['auto', 'scroll'].includes(s.overflowX) || ['auto', 'scroll'].includes(s.overflowY)) return true;
                                  cur = cur.parentElement;
                                }
                                return false;
                              };
                              for (const btn of p.querySelectorAll('button')) {
                                const cs = getComputedStyle(btn);
                                if (btn.hidden || cs.display === 'none' || cs.visibility === 'hidden') continue;
                                const br = btn.getBoundingClientRect();
                                if (br.width < 2 || br.height < 2) continue;
                                if (isScrolledOut(btn, br)) continue;
                                if (br.top < 0 || br.bottom > window.innerHeight || br.left < 0 || br.right > window.innerWidth) continue;
                                const hit = document.elementFromPoint(br.left + br.width / 2, br.top + br.height / 2);
                                if (!hit || (hit !== btn && !btn.contains(hit))) {
                                  errs.push(`Drawer button overlapped (${btn.id || btn.textContent.trim()}): hit=${hit?.tagName}.${hit?.className}`);
                                }
                              }
                              for (const el of p.querySelectorAll('span,strong,button,select,a,li,p,div,pre,details,summary')) {
                                const cs = getComputedStyle(el);
                                if (el.hidden || cs.display === 'none' || cs.visibility === 'hidden' || el.clientWidth === 0 || el.clientHeight === 0) continue;
                                if (el.scrollWidth > el.clientWidth + 2) {
                                  const ell = cs.textOverflow === 'ellipsis' && cs.overflowX !== 'visible';
                                  if (!ell && !hasScrollAncestor(el)) errs.push(`Drawer clipped: <${el.tagName} class="${el.className}"> sw=${el.scrollWidth} cw=${el.clientWidth}`);
                                }
                              }
                              const bs = document.getElementById('brain-scroll');
                              const threadH = bs ? bs.getBoundingClientRect().height : 0;
                              if (threadH < 100) errs.push(`Drawer brain-scroll too short: ${threadH}`);
                              return { open: p.classList.contains('is-drawer-open'), right: r.right, left: r.left, w: r.width, h: r.height, clW: cl.width, errs };
                            })()""",
                            "returnByValue": True,
                        },
                    )
                    dv = (dres.get("result") or {}).get("value") or {}
                    if not dv.get("open") or dv.get("left", 9999) >= w or dv.get("w", 0) < 250 or dv.get("errs"):
                        raise AssertionError(f"[drawer {mode} {w}x{h}] Brain drawer layout issues: {dv}")
                    dshot = cdp.send("Page.captureScreenshot", {"format": "png"})
                    dpath = save_dir / f"ui_{w}x{h}_{mode}_drawer.png"
                    dpath.write_bytes(base64.b64decode(dshot["data"]))
                    saved.append(dpath)
                    cdp.send("Runtime.evaluate", {"expression": "document.getElementById('brain-drawer-close').click()", "returnByValue": True})
                    print(f"OK [drawer {mode} {w}x{h}] drawer open width={dv['w']:.1f}px left={dv['left']:.1f}px")
        return saved
    finally:
        if cdp:
            cdp.close()
        proc.kill()
        try:
            proc.wait(timeout=3)
        except Exception:
            pass
        if ephemeral_srv:
            ephemeral_srv.should_exit = True
        if clean_ws:
            sandbox._rmtree_win(clean_ws)
        sandbox._rmtree_win(ud)


if __name__ == "__main__":
    out_arg = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    run_checks(out_dir=out_arg)

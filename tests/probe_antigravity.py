"""Standalone Phase 0 probe for the real local Antigravity ConversationService."""

import json
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

_SECRET_RE = re.compile(
    r"(AIza[0-9A-Za-z_-]{20,}|sk-[0-9A-Za-z_-]{16,}|nvapi-[0-9A-Za-z_-]{16,}|Bearer\s+[0-9A-Za-z._-]+|ghp_[0-9A-Za-z]{20,}|AKIA[0-9A-Z]{16})"
)


def _redact(obj):
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    raw = json.dumps(obj, indent=2, ensure_ascii=False)
    if csrf and len(csrf) > 4:
        raw = raw.replace(csrf, "[REDACTED_CSRF]")
    raw = _SECRET_RE.sub("[REDACTED_SECRET]", raw)
    return json.loads(raw)


def _call(addr: str, csrf: str, method: str, payload: dict, timeout: float = 5.0) -> tuple[int, dict | str]:
    req = urllib.request.Request(
        f"http://{addr}/product.v1.ConversationService/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            txt = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(txt)
            except ValueError:
                return resp.status, txt
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, body


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    out_dir = root / "docs" / "audit_logs" / "probe"
    out_dir.mkdir(parents=True, exist_ok=True)

    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    proj = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()

    report: dict = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "addr": addr,
        "has_csrf": bool(csrf),
        "project_id": proj,
        "list_conversations": None,
        "create_conversation": None,
        "get_conversation_polls": [],
        "conclusion": "",
    }

    if not addr or not csrf:
        report["conclusion"] = "UNREACHABLE: Missing ANTIGRAVITY_LS_ADDRESS or ANTIGRAVITY_CSRF_TOKEN in environment."
        (out_dir / "probe_result.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(report["conclusion"])
        return 1

    try:
        st_l, res_l = _call(addr, csrf, "ListConversations", {"pageSize": 5, "includeArchived": False})
        report["list_conversations"] = _redact({"status": st_l, "body": res_l})
        print(f"ListConversations HTTP={st_l} keys={list(res_l.keys()) if isinstance(res_l, dict) else type(res_l)}")
    except Exception as exc:
        report["list_conversations"] = {"error": str(exc)}
        report["conclusion"] = f"UNREACHABLE: ListConversations failed: {exc}"
        (out_dir / "probe_result.json").write_text(json.dumps(_redact(report), indent=2), encoding="utf-8")
        print(report["conclusion"])
        return 1

    create_payload = {
        "title": "agent-orch host probe",
        "model": "flash",
        "tags": ["agent-orch-probe"],
        "prompt": [{"text": "Reply with exactly: PROBE_ACK followed by one short sentence confirming you saw this prompt."}],
    }
    if proj:
        create_payload["projectId"] = proj

    try:
        st_c, res_c = _call(addr, csrf, "CreateConversation", create_payload, timeout=10.0)
        report["create_conversation"] = _redact({"status": st_c, "body": res_c})
        print(f"CreateConversation HTTP={st_c} keys={list(res_c.keys()) if isinstance(res_c, dict) else type(res_c)}")
    except Exception as exc:
        report["create_conversation"] = {"error": str(exc)}
        report["conclusion"] = f"CreateConversation failed: {exc}"
        (out_dir / "probe_result.json").write_text(json.dumps(_redact(report), indent=2), encoding="utf-8")
        print(report["conclusion"])
        return 1

    conv_obj = res_c.get("conversation") if isinstance(res_c, dict) else None
    cid = (conv_obj or {}).get("id") or (res_c.get("id") if isinstance(res_c, dict) else "")
    if not cid:
        report["conclusion"] = "CreateConversation returned no conversation.id."
        (out_dir / "probe_result.json").write_text(json.dumps(_redact(report), indent=2), encoding="utf-8")
        print(report["conclusion"])
        return 1

    deadline = time.monotonic() + 60.0
    idle_streak = 0
    seen_running = False
    last_raw = ""
    poll_idx = 0
    while time.monotonic() < deadline:
        elapsed = round(60.0 - (deadline - time.monotonic()), 2)
        try:
            st_g, res_g = _call(addr, csrf, "GetConversation", {"conversationId": cid}, timeout=5.0)
            red = _redact({"poll": poll_idx, "elapsed_sec": elapsed, "status": st_g, "body": res_g})
        except Exception as exc:
            red = {"poll": poll_idx, "elapsed_sec": elapsed, "error": str(exc)}
        cur_raw = json.dumps(red.get("body"), sort_keys=True)
        run_state = ((red.get("body") or {}).get("state") or {}).get("runState") if isinstance(red.get("body"), dict) else None
        if cur_raw != last_raw or poll_idx == 0:
            report["get_conversation_polls"].append(red)
            last_raw = cur_raw
            print(f"GetConversation poll={poll_idx} t={elapsed}s runState={run_state}")
        if run_state == "RUN_STATE_RUNNING":
            seen_running = True
            idle_streak = 0
        elif run_state == "RUN_STATE_IDLE" and seen_running:
            idle_streak += 1
            if idle_streak >= 2:
                break
        elif run_state == "RUN_STATE_IDLE" and poll_idx >= 10 and not seen_running:
            # Give up to ~20s in case run transitions slowly from IDLE->RUNNING, then continue up to 30s
            if elapsed >= 25.0:
                break
        poll_idx += 1
        time.sleep(2.0)

    report["summary"] = {
        "conversation_id": cid,
        "total_polls": poll_idx + 1,
        "distinct_shapes_recorded": len(report["get_conversation_polls"]),
        "seen_running": seen_running,
    }
    has_reply_field = any(
        any(k in ((p.get("body") or {})) for k in ("messages", "reply", "response", "turns"))
        for p in report["get_conversation_polls"]
    )
    report["conclusion"] = (
        "ConversationService returned reply field."
        if has_reply_field
        else "NO_REPLY_IN_API: GetConversation returns only metadata/annotations/state(summary, runState, updateTime); reply is IDE-only."
    )
    (out_dir / "probe_result.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved probe_result.json ({len(report['get_conversation_polls'])} distinct shapes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

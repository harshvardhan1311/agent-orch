"""BrainAdapter interface plus Antigravity-linked and Standalone implementations."""

from abc import ABC, abstractmethod
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request

import model_config
import plan_engine
import runner

_SECRET_RE = re.compile(r"(AIza[0-9A-Za-z_-]{20,}|sk-[0-9A-Za-z_-]{16,}|nvapi-[0-9A-Za-z_-]{16,}|Bearer\s+[0-9A-Za-z._-]+)")
_TRIVIAL_WORDS = {
    "hi", "hii", "hello", "hey", "heya", "yo", "sup", "hola", "namaste",
    "thanks", "thank you", "thx", "ok", "okay", "cool", "nice", "test", "ping",
}
_VAGUE_VERBS = {"fix", "improve", "refactor", "build", "make", "update", "change", "add", "create", "check", "help"}


def redact_secrets(text: str) -> str:
    """Mask common token patterns before surfacing messages to UI state."""
    if not text:
        return ""
    masked = _SECRET_RE.sub("[REDACTED]", text)
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")
    if csrf and len(csrf) > 6:
        masked = masked.replace(csrf, "[REDACTED]")
    return masked


def _windows_safe_verify(cmd: str, venv_py: str) -> str:
    s = (cmd or "").strip()
    if not s or os.name != "nt":
        return s
    if re.search(r"\bgrep\b|\btest\s+-[fe]\b|/tmp/|\s&\s", s):
        return f'"{venv_py}" -m compileall -q .'
    if s.startswith("python ") and Path(venv_py).is_file():
        return f'"{venv_py}" ' + s[7:]
    if s.startswith("pytest"):
        return f'"{venv_py}" -m ' + s
    return s


def _venv_py(cwd: Path) -> str:
    for cand in (
        cwd / ".venv" / "Scripts" / "python.exe",
        Path(__file__).resolve().parent / ".venv" / "Scripts" / "python.exe",
    ):
        if cand.is_file():
            return str(cand)
    return "python"


class BrainAdapter(ABC):
    """Abstract coordinator brain interface for prompt intake, planning, and verdict reaction."""

    @abstractmethod
    def check_link(self, cwd: str) -> dict:
        """Return connectivity metadata without leaking tokens or secrets."""

    @abstractmethod
    def plan_prompt(self, prompt: str, cwd: str, comp_mode: str, agents: list[dict], model: str) -> dict:
        """Classify trivial/ambiguous prompts or decompose into an editable execution plan."""

    @abstractmethod
    def react_to_verdict(self, prompt: str, comp_result: dict, agents: list[dict], model: str) -> dict:
        """Summarize `comp` feedback into a Brain reaction and final Output text."""


class StandaloneBrainAdapter(BrainAdapter):
    """Runs planning and verdict synthesis locally using a configured OpenCode Brain model."""

    name = "standalone"

    def check_link(self, cwd: str) -> dict:
        return {"available": True, "mode": "standalone", "reason": "Local OpenCode Brain ready"}

    def _classify_fast_path(self, prompt: str, cwd: str) -> dict | None:
        raw = prompt.strip()
        cleaned = re.sub(r"[^\w\s]", "", raw.lower()).strip()
        if not cleaned or cleaned in _TRIVIAL_WORDS or cleaned in {"how are you", "who are you", "what do you do"}:
            return {
                "kind": "trivial",
                "message": (
                    "Ready. Describe a concrete change you want built or fixed in this workspace, "
                    "and I will break it into agent sections, run OpenCode workers, and verify the output."
                ),
            }
        words = cleaned.split()
        has_file = "." in raw or "/" in raw or "\\" in raw
        if len(words) <= 3 and not has_file and words[0] in _VAGUE_VERBS:
            files = plan_engine._repo_files(cwd, limit=8)
            sample = files[0] if files else "main.py"
            return {
                "kind": "clarify",
                "message": "Your request is brief. Choose a focused direction below or add detail:",
                "chips": [
                    f"Inspect {sample} and fix bugs with verification tests",
                    f"Add unit tests covering edge cases in {sample}",
                    "Summarize workspace architecture and suggest next fixes",
                ][:3],
            }
        return None

    def plan_prompt(self, prompt: str, cwd: str, comp_mode: str, agents: list[dict], model: str) -> dict:
        if quick := self._classify_fast_path(prompt, cwd):
            return quick

        cwd_path = Path(cwd).resolve()
        venv_py = _venv_py(cwd_path)
        if comp_mode == "race":
            racers = agents[:3]
            rows = []
            for idx, a in enumerate(racers):
                chosen = a.get("model") or "Auto"
                eff_model = model_config.resolve_auto_model("fast", prompt, idx) if chosen == "Auto" else chosen
                rows.append({
                    "id": a["id"],
                    "title": f"Candidate {idx + 1}: {prompt[:48]}",
                    "role": f"Race #{idx + 1}",
                    "agent_id": a["id"],
                    "model": chosen,
                    "resolved_model": eff_model,
                    "subtask": prompt,
                    "target_files": [],
                    "verify_cmd": f'"{venv_py}" -m compileall -q .',
                    "depends_on": [],
                })
            return {"kind": "plan", "message": f"Prepared {len(rows)} isolated Race candidates.", "rows": rows}

        files = plan_engine._repo_files(cwd, limit=25)
        cfg = runner.load_config()
        binary = shutil.which(cfg.get("opencode_bin", "opencode") or "opencode")
        brain_model = (model or "").strip() or cfg.get("tiers", {}).get("brain") or cfg.get("tiers", {}).get("reasoning") or ""
        parsed_rows: list[dict] = []
        note = ""

        if binary and brain_model:
            slots = [a["id"] for a in agents[:4]]
            spec_prompt = (
                "Split this coding goal into 2-3 scoped subtasks forming a dependency DAG.\n"
                f"Workspace files:\n{chr(10).join(files) or '(empty)'}\n"
                f"Goal: {prompt}\n"
                f"OS: Windows. Use Python checks like `{venv_py} -m py_compile <file>` or `{venv_py} -m unittest`; "
                "NEVER use grep, test -f, /tmp, or background '&'.\n"
                "Return ONLY a JSON array of objects with keys: title, role, subtask, target_files (list), verify_cmd, depends_on (list of 0-based indices or empty)."
            )
            cmd = [binary, "run", "-m", brain_model, "--archived"]
            if url := str(cfg.get("attach_url") or "").strip():
                cmd.extend(["--server", url])
            try:
                proc = subprocess.run(cmd, cwd=cwd, input=spec_prompt, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
                raw = re.sub(r"```[a-zA-Z]*", "", proc.stdout or "").strip()
                m = re.search(r"\[.*\]", raw, re.S)
                data = json.loads(m.group(0) if m else raw)
                if isinstance(data, list) and data:
                    for idx, item in enumerate(data[: len(agents)]):
                        if not isinstance(item, dict):
                            continue
                        a = agents[idx]
                        role = str(item.get("role") or ("Tests" if idx == 2 else ("Core" if idx == 0 else "Checks")))[:20]
                        chosen = a.get("model") or "Auto"
                        eff_model = model_config.resolve_auto_model(role, str(item.get("subtask") or ""), idx) if chosen == "Auto" else chosen
                        deps_raw = item.get("depends_on") or []
                        deps = [agents[d]["id"] for d in deps_raw if isinstance(d, int) and 0 <= d < idx]
                        parsed_rows.append({
                            "id": a["id"],
                            "title": str(item.get("title") or f"Section {idx + 1}")[:70],
                            "role": role,
                            "agent_id": a["id"],
                            "model": chosen,
                            "resolved_model": eff_model,
                            "subtask": str(item.get("subtask") or item.get("title") or prompt),
                            "target_files": [str(f) for f in (item.get("target_files") or []) if isinstance(f, str)],
                            "verify_cmd": _windows_safe_verify(str(item.get("verify_cmd") or ""), venv_py),
                            "depends_on": deps,
                        })
            except Exception as exc:
                note = f" (local planner fallback after error: {redact_secrets(str(exc)[:100])})"

        if not parsed_rows:
            defaults = [
                ("Core Implementation", "Implementer", f"{prompt}\nFocus on the primary implementation file(s)."),
                ("Validation & Tests", "Verifier", f"Add/update verification checks or tests for: {prompt}"),
            ]
            for idx, (title, role, sub) in enumerate(defaults[: max(1, min(2, len(agents)))]):
                a = agents[idx]
                chosen = a.get("model") or "Auto"
                parsed_rows.append({
                    "id": a["id"],
                    "title": title,
                    "role": role,
                    "agent_id": a["id"],
                    "model": chosen,
                    "resolved_model": model_config.resolve_auto_model(role, sub, idx) if chosen == "Auto" else chosen,
                    "subtask": sub,
                    "target_files": [],
                    "verify_cmd": f'"{venv_py}" -m compileall -q .' if idx == 1 else "",
                    "depends_on": [agents[0]["id"]] if idx == 1 else [],
                })
        return {"kind": "plan", "message": f"Planned {len(parsed_rows)} agent section(s){note}.", "rows": parsed_rows}

    def react_to_verdict(self, prompt: str, comp_result: dict, agents: list[dict], model: str) -> dict:
        overall = comp_result.get("overall", "FAIL")
        mode = comp_result.get("mode", "split")
        failing = comp_result.get("failing_agents") or []
        summary = comp_result.get("summary") or ""
        if overall == "PASS":
            if mode == "race":
                cands = comp_result.get("candidates") or []
                w = cands[0] if cands else {}
                reaction = f"PASS: Verified Race winner is {w.get('name')} ({w.get('model_used')}). Review diff or apply to workspace."
            else:
                reaction = f"PASS: {summary}"
        else:
            first = failing[0] if failing else {}
            reaction = f"Retry {first.get('name', 'agent')} because: {first.get('reason', 'verification failed')}"

        lines = [f"# Output Summary ({overall})", f"Goal: {prompt}", f"Mode: {mode.title()}", "", f"Verdict: {summary}", ""]
        for a in agents:
            if not a.get("assigned") and a.get("status") == "idle":
                continue
            files = ", ".join(a.get("files_changed") or []) or "none"
            lines.append(f"- {a['name']} [{a.get('model_used') or a.get('model')}]: {a.get('status')} ({a.get('duration_sec', 0)}s) | files: {files}")
        if failing:
            lines.extend(["", "Needs attention:"] + [f"- {f['name']}: {f['reason']}" for f in failing])
        return {"reaction": redact_secrets(reaction), "final_text": redact_secrets("\n".join(lines))}


class AntigravityBrainAdapter(BrainAdapter):
    """Bridges to verified local Antigravity ConversationService + MCP, falling back safely to Standalone."""

    name = "antigravity"

    def __init__(self, standalone: StandaloneBrainAdapter) -> None:
        self._standalone = standalone
        self.force_unlink = False

    def _ls_call(self, method: str, payload: dict, timeout: float = 1.5) -> dict:
        addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
        if not addr or not csrf:
            raise ConnectionError("ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not present in environment")
        req = urllib.request.Request(
            f"http://{addr}/product.v1.ConversationService/{method}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1", "x-antigravity-csrf-token": csrf},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def check_link(self, cwd: str) -> dict:
        if self.force_unlink:
            return {"available": False, "mode": "standalone", "fallback": True, "reason": "Antigravity link disconnected"}
        mcp_hb = Path(cwd).resolve() / ".agent-orch" / "mcp_heartbeat.json"
        mcp_recent = False
        if mcp_hb.is_file():
            try:
                hb = json.loads(mcp_hb.read_text(encoding="utf-8"))
                mcp_recent = (time.time() - float(hb.get("ts") or 0)) < 3600
            except Exception:
                pass
        try:
            res = self._ls_call("ListConversations", {"pageSize": 1}, timeout=1.5)
            if not isinstance(res, dict) or not isinstance(res.get("conversations"), list):
                raise ValueError("ConversationService handshake returned unexpected payload")
            return {"available": True, "mode": "antigravity", "fallback": False, "mcp_seen": mcp_recent, "reason": "Antigravity ConversationService handshake verified"}
        except Exception as exc:
            return {"available": False, "mode": "standalone", "fallback": True, "mcp_seen": mcp_recent, "reason": redact_secrets(str(exc) or "Antigravity link unreachable")}

    def handoff_conversation(self, title: str, prompt_text: str) -> dict:
        if self.force_unlink:
            return {"ok": False, "error": "Antigravity link disconnected; fell back to Standalone."}
        payload = {"title": title[:80], "model": "flash", "tags": ["agent-orch"], "prompt": [{"text": prompt_text}]}
        if pid := os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip():
            payload["projectId"] = pid
        try:
            res = self._ls_call("CreateConversation", payload, timeout=3.0)
            cid = (res.get("conversation") or {}).get("id") or ""
            return {"ok": True, "conversation_id": cid}
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(str(exc))}

    def plan_prompt(self, prompt: str, cwd: str, comp_mode: str, agents: list[dict], model: str) -> dict:
        link = self.check_link(cwd)
        out = self._standalone.plan_prompt(prompt, cwd, comp_mode, agents, model)
        out["link"] = link
        return out

    def react_to_verdict(self, prompt: str, comp_result: dict, agents: list[dict], model: str) -> dict:
        out = self._standalone.react_to_verdict(prompt, comp_result, agents, model)
        out["link"] = self.check_link(".")
        return out

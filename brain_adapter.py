"""BrainAdapter interface plus Antigravity-linked and Standalone implementations."""

from abc import ABC, abstractmethod
from collections.abc import Callable
import json
import logging
import os
from pathlib import Path
import re
import time
import urllib.error
import urllib.request

import failover
import fs_utils
import model_config
import plan_engine
import redact
import runner

_TRIVIAL_WORDS = {
    "hi", "hii", "hello", "hey", "heya", "yo", "sup", "hola", "namaste",
    "thanks", "thank you", "thx", "ok", "okay", "cool", "nice", "test", "ping",
}
_VAGUE_VERBS = {"fix", "improve", "refactor", "build", "make", "update", "change", "add", "create", "check", "help"}
LINK_TTL_SEC = 60.0
redact_secrets = redact.redact_secrets
_LOG = logging.getLogger("agent_orch.brain")
_SEEN_ADVISORY_RETRIES: set[tuple[str, str]] = set()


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
    """Abstract coordinator brain interface for prompt intake, planning, review, and conflict help."""

    @abstractmethod
    def check_link(self, cwd: str, allow_cached: bool = False) -> dict:
        """Return connectivity metadata without leaking tokens or secrets."""

    @abstractmethod
    def plan_prompt(
        self,
        prompt: str,
        cwd: str,
        comp_mode: str,
        agents: list[dict],
        model: str,
        context_items: list[dict] | None = None,
        optimizer_hints: dict | None = None,
        timeout_override: int | None = None,
        approved_paid: set[str] | list[str] | None = None,
        prompt_fn: Callable[..., str] | None = None,
    ) -> dict:
        """Classify trivial/ambiguous prompts or decompose into an editable execution plan."""

    @abstractmethod
    def review(
        self,
        comp_report: dict,
        prompt: str,
        agents: list[dict],
        model: str,
        cwd: str = ".",
        context_items: list[dict] | None = None,
        timeout_override: int | None = None,
        approved_paid: set[str] | list[str] | None = None,
        prompt_fn: Callable[..., str] | None = None,
    ) -> dict:
        """Review comp_report and return final summary plus optional retry recommendation."""

    @abstractmethod
    def resolve_conflict(
        self,
        conflict: dict,
        prompt: str,
        model: str,
        cwd: str = ".",
        timeout_override: int | None = None,
        approved_paid: set[str] | list[str] | None = None,
        prompt_fn: Callable[..., str] | None = None,
    ) -> str:
        """Merge a conflicted file cleanly using the Brain model or deterministic fallback."""


_RETRY_AGENT_RE = re.compile(r"RETRY[_\s-]*AGENT\b[*`_]*\s*[:\-]\s*(.+)$", re.I)
_RETRY_TIER_RE = re.compile(r"^[*`_]*tier\s*[:=]\s*([A-Za-z]+)[*`_]*$", re.I)


def parse_retry_agent_line(reply: str) -> tuple[str | None, str, str]:
    """Parse RETRY_AGENT line tolerating **, backticks, bullets, case, whitespace, and optional | tier=."""
    for raw_ln in (reply or "").splitlines():
        ln = re.sub(r"^(?:\s*(?:[-*+•]|\d+\.|>)\s*)+", "", raw_ln.strip())
        ln = ln.strip().strip("*`_ ")
        m = _RETRY_AGENT_RE.search(ln)
        if not m:
            continue
        rhs = m.group(1).strip().strip("*`_ ")
        parts = [p.strip().strip("*`_ ") for p in rhs.split("|")]
        parts = [p for p in parts if p]
        if not parts:
            continue
        cand_id = re.sub(r"^[*`_<>'\"\[]+|[*`_<>'\"\]]+$", "", parts[0].split()[0] if parts[0] else "").strip()
        if not cand_id:
            continue
        tier_val = ""
        reason_parts: list[str] = []
        for p in parts[1:]:
            tm = _RETRY_TIER_RE.match(p)
            if tm:
                t_low = tm.group(1).strip().lower()
                if t_low in ("fast", "reasoning", "same"):
                    tier_val = t_low
            else:
                clean_p = p.strip().strip("*`_ ")
                if clean_p:
                    reason_parts.append(clean_p)
        reason = " | ".join(reason_parts).strip()
        return cand_id, reason, tier_val
    return None, "", ""


def select_retry_target(
    cand_id: str | None,
    cand_reason: str,
    cand_tier: str,
    comp_report: dict,
    valid_ids: set[str],
) -> tuple[str | None, str, str, dict | None, dict | None]:
    """Enforce RETRY_AGENT hygiene: ignore on PASS, require valid failing candidate via failure_kind/attempts."""
    overall = str(comp_report.get("overall") or "").strip().upper()
    if overall == "PASS":
        adv = None
        if cand_id:
            adv = {"agent_id": cand_id, "reason": redact_secrets(cand_reason), "tier": cand_tier}
            key = (f"{comp_report.get('mode', '')}:{comp_report.get('prompt', '')[:80]}", f"{cand_id}:{cand_reason[:60]}")
            if key not in _SEEN_ADVISORY_RETRIES:
                _SEEN_ADVISORY_RETRIES.add(key)
                _LOG.info("Advisory RETRY_AGENT ignored (comp.overall=PASS): %s (%s)", cand_id, redact_secrets(cand_reason or cand_tier or "advisory"))
        return None, "", "", None, adv

    if not cand_id:
        return None, "", "", None, None
    if cand_id not in valid_ids:
        return None, "", "", {"agent_id": cand_id, "reason": redact_secrets(cand_reason), "tier": cand_tier}, None

    cands = [c for c in (comp_report.get("candidates") or []) if isinstance(c, dict) and c.get("agent_id")]
    if not cands:
        return cand_id, redact_secrets(cand_reason), cand_tier, None, None

    failed = [
        c for c in cands
        if (not c.get("verify_passed")) and str(c.get("failure_kind") or "") != "blocked_by_dependency"
    ]
    failed.sort(key=lambda c: (int(c.get("attempts") or 1), 0 if c.get("failure_kind") in ("verify_failed", "rate_limit", "timeout", "out_of_scope") else 1))
    failed_ids = {str(c["agent_id"]) for c in failed}

    if cand_id in failed_ids:
        return cand_id, redact_secrets(cand_reason), cand_tier, None, None
    if failed:
        chosen = failed[0]
        cid = str(chosen["agent_id"])
        fk = str(chosen.get("failure_kind") or "verify_failed")
        msg = cand_reason or f"Targeted actual failing candidate {cid} ({fk}, attempts={chosen.get('attempts') or 1}) instead of {cand_id}"
        return cid, redact_secrets(msg), cand_tier, None, {"agent_id": cand_id, "reason": f"Redirected from non-failing {cand_id} to {cid}", "tier": cand_tier}
    # No candidate actually failed (e.g. only conflict or passing agents)
    return None, "", "", None, {"agent_id": cand_id, "reason": redact_secrets(cand_reason or "No failing candidate in report"), "tier": cand_tier}


def _detect_test_cmd(cwd_path: Path, venv_py: str) -> tuple[str, str]:
    """Return (verify_cmd, label) if a test suite/runner is detectable in cwd_path, else ('', '')."""
    skip_dirs = {".git", ".orch", ".agent-orch", ".venv", "venv", "node_modules", "__pycache__", "dist", "build"}
    py_tests: list[Path] = []
    for root, dirs, fnames in os.walk(cwd_path):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for fn in fnames:
            if (fn.startswith("test_") and fn.endswith(".py")) or fn.endswith("_test.py") or fn == "tests.py":
                py_tests.append(Path(root) / fn)
        if len(py_tests) >= 4:
            break

    has_pytest = any((cwd_path / name).is_file() for name in ("pytest.ini", "conftest.py"))
    if not has_pytest:
        for cfg_name in ("pyproject.toml", "setup.cfg"):
            fp = cwd_path / cfg_name
            if fp.is_file():
                try:
                    if "pytest" in fp.read_text(encoding="utf-8", errors="ignore").lower():
                        has_pytest = True
                        break
                except OSError:
                    pass
    if not has_pytest:
        for tf in py_tests[:4]:
            try:
                if "import pytest" in tf.read_text(encoding="utf-8", errors="ignore"):
                    has_pytest = True
                    break
            except OSError:
                pass
    if has_pytest:
        return f'"{venv_py}" -m pytest', "pytest"
    if py_tests:
        return f'"{venv_py}" -m unittest', "unittest"

    pkg_json = cwd_path / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8", errors="ignore"))
            t_script = str(((pkg.get("scripts") or {}).get("test") or "")).strip()
            if t_script and "no test specified" not in t_script.lower():
                return "npm test", "npm test"
        except (OSError, ValueError):
            pass
    if (cwd_path / "Cargo.toml").is_file():
        return "cargo test", "cargo test"
    if (cwd_path / "go.mod").is_file():
        for p in cwd_path.glob("*_test.go"):
            if p.is_file():
                return "go test ./...", "go test"
    if list(cwd_path.glob("*.sln")) or list(cwd_path.glob("*.csproj")):
        return "dotnet test", "dotnet test"
    return "", ""


def _scope_fallback_subtask(prompt: str, ctx_paths: list[str], files: list[str]) -> str:
    """Summarize user request into a concise scoped subtask instead of dumping the raw prompt."""
    clean_lines = [ln.strip() for ln in (prompt or "").splitlines() if ln.strip() and not ln.strip().startswith("```")]
    first = " ".join(clean_lines)[:220].strip()
    if len(" ".join(clean_lines)) > 220:
        first = first.rsplit(" ", 1)[0].rstrip(",.;:") + "..."
    scope_items = ctx_paths[:4] or files[:4]
    scope_note = f" Target files/modules: {', '.join(scope_items)}." if scope_items else ""
    return f"Implement requested change cleanly: {first}.{scope_note}".strip()


class StandaloneBrainAdapter(BrainAdapter):
    """Runs planning, comp_report review, and conflict resolution locally via OpenCode Brain."""

    name = "standalone"

    def __init__(self, prompt_fn: Callable[..., str] | None = None) -> None:
        self._prompt_fn = prompt_fn

    def check_link(self, cwd: str, allow_cached: bool = False) -> dict:
        return {"available": True, "mode": "standalone", "reason": "Local OpenCode Brain ready"}

    def _classify_fast_path(self, prompt: str, cwd: str) -> dict | None:
        raw = prompt.strip()
        cleaned = re.sub(r"[^\w\s]", "", raw.lower()).strip()
        if not cleaned or cleaned in _TRIVIAL_WORDS or cleaned in {"how are you", "who are you", "what do you do"}:
            return {
                "kind": "trivial",
                "engine": "local fallback",
                "message": (
                    "Ready. Describe a concrete change you want built or fixed in this workspace, "
                    "and I will break it into agent sections, run isolated workers, and review the result."
                ),
            }
        words = cleaned.split()
        has_file = "." in raw or "/" in raw or "\\" in raw or "@" in raw
        if len(words) <= 3 and not has_file and words[0] in _VAGUE_VERBS:
            files = runner.repo_files(cwd, limit=8)
            sample = files[0] if files else "main.py"
            return {
                "kind": "clarify",
                "engine": "local fallback",
                "message": "Your request is brief. Choose a focused direction below or add detail:",
                "chips": [
                    f"Inspect {sample} and fix bugs with verification tests",
                    f"Add unit tests covering edge cases in {sample}",
                    "Summarize workspace architecture and suggest next fixes",
                ][:3],
            }
        return None

    def plan_prompt(
        self,
        prompt: str,
        cwd: str,
        comp_mode: str,
        agents: list[dict],
        model: str,
        context_items: list[dict] | None = None,
        optimizer_hints: dict | None = None,
        timeout_override: int | None = None,
        approved_paid: set[str] | list[str] | None = None,
        prompt_fn: Callable[..., str] | None = None,
    ) -> dict:
        if quick := self._classify_fast_path(prompt, cwd):
            return quick
        active_prompt_fn = prompt_fn or self._prompt_fn

        cwd_path = Path(cwd).resolve()
        venv_py = _venv_py(cwd_path)
        ctx_items = list(context_items or [])
        ctx_paths = [str(c.get("path")) for c in ctx_items if c.get("path")]
        ctx_block, ctx_stats = fs_utils.read_context_snippets(cwd_path, ctx_items, redact_fn=redact_secrets)
        hints = dict(optimizer_hints or {})
        r_depth = str(hints.get("reasoning_depth") or "")
        s_secs = int(hints.get("suggested_sections") or 0)

        if comp_mode == "race":
            racers = agents[:3]
            rows = []
            sub_ctx = f"\n\nContext files: {', '.join(ctx_paths)}" if ctx_paths else ""
            for idx, a in enumerate(racers):
                chosen = a.get("model") or "Auto"
                eff_model = model_config.resolve_auto_model("fast", prompt, idx, reasoning_depth=r_depth, suggested_sections=s_secs, section_tier="fast") if chosen == "Auto" else chosen
                rows.append({
                    "id": a["id"],
                    "title": f"Candidate {idx + 1}: {prompt[:48]}",
                    "role": f"Race #{idx + 1}",
                    "tier": "fast",
                    "agent_id": a["id"],
                    "model": chosen,
                    "resolved_model": eff_model,
                    "subtask": f"{prompt}{sub_ctx}",
                    "target_files": list(a.get("target_files") or ctx_paths),
                    "context_files": ctx_paths,
                    "verify_cmd": f'"{venv_py}" -m compileall -q .',
                    "depends_on": [],
                })
            return {
                "kind": "plan",
                "engine": "local fallback",
                "is_fallback": False,
                "fallback_reason": "",
                "omitted_tests_reason": "",
                "message": f"Prepared {len(rows)} isolated Race candidates.",
                "rows": rows,
                "context_stats": ctx_stats,
            }

        files = runner.repo_files(cwd_path, limit=25)
        cfg = runner.load_config()
        brain_model = (model or "").strip() or cfg.get("tiers", {}).get("brain") or cfg.get("tiers", {}).get("reasoning") or ""
        parsed_rows: list[dict] = []
        note = ""
        fallback_reason = ""
        used_llm = False

        if brain_model:
            spec_prompt = (
                "Split this coding goal into 2-3 scoped subtasks forming a dependency DAG.\n"
                f"Workspace files:\n{chr(10).join(files) or '(empty)'}\n"
                + (f"Attached context:\n{ctx_block}\n" if ctx_block else "")
                + f"Goal: {prompt}\n"
                + f"OS: Windows. Use Python checks like `{venv_py} -m py_compile <file>` or `{venv_py} -m unittest`; "
                "NEVER use grep, test -f, /tmp, or background '&'.\n"
                "IMPORTANT: If section B's edits or verify_cmd imports, tests, compiles, or reads files owned/created by section A, MUST include A's 0-based index in B's depends_on so B starts from A's changes.\n"
                'Return ONLY a JSON array of objects with keys: title, role, tier ("fast" or "reasoning"), subtask, target_files (list), verify_cmd, depends_on (list of 0-based indices or empty).'
            )
            brain_t = int(timeout_override if (timeout_override is not None and int(timeout_override) > 0) else failover.resolve_timeouts(cfg).get("brain", 90))
            try:
                out, used_brain, _ = failover.run_prompt_with_failover(
                    spec_prompt,
                    cwd=str(cwd_path),
                    model=brain_model,
                    tier="brain",
                    timeout=brain_t,
                    call_fn=active_prompt_fn or runner.run_prompt,
                    approved_paid=approved_paid,
                    cfg=cfg,
                )
                brain_model = used_brain or brain_model
                raw = re.sub(r"```[a-zA-Z]*", "", out).strip()
                m = re.search(r"\[.*\]", raw, re.S)
                data = json.loads(m.group(0) if m else raw)
                if isinstance(data, list) and data:
                    for idx, item in enumerate(data[: len(agents)]):
                        if not isinstance(item, dict):
                            continue
                        a = agents[idx]
                        role = str(item.get("role") or ("Tests" if idx == 2 else ("Core" if idx == 0 else "Checks")))[:20]
                        sec_tier = model_config.normalize_section_tier(item.get("tier"))
                        sub_txt = str(item.get("subtask") or item.get("title") or prompt)
                        chosen = a.get("model") or "Auto"
                        eff_model = model_config.resolve_auto_model(
                            role,
                            sub_txt,
                            idx,
                            reasoning_depth=r_depth,
                            suggested_sections=s_secs,
                            section_tier=sec_tier,
                        ) if chosen == "Auto" else chosen
                        deps_raw = item.get("depends_on") or []
                        deps = [
                            agents[d]["id"]
                            for d in deps_raw
                            if isinstance(d, int) and 0 <= d < min(len(data), len(agents)) and d != idx
                        ]
                        tfiles = [str(f) for f in (item.get("target_files") or []) if isinstance(f, str)] or list(a.get("target_files") or [])
                        if ctx_paths and idx == 0:
                            for cp in ctx_paths:
                                if cp not in tfiles:
                                    tfiles.append(cp)
                        parsed_rows.append({
                            "id": a["id"],
                            "title": str(item.get("title") or f"Section {idx + 1}")[:70],
                            "role": role,
                            "tier": sec_tier or ("reasoning" if "reason" in eff_model.lower() else "fast"),
                            "agent_id": a["id"],
                            "model": chosen,
                            "resolved_model": eff_model,
                            "subtask": sub_txt,
                            "target_files": tfiles,
                            "context_files": ctx_paths,
                            "verify_cmd": _windows_safe_verify(str(item.get("verify_cmd") or ""), venv_py),
                            "depends_on": deps,
                        })
                    used_llm = bool(parsed_rows)
                    if not used_llm:
                        fallback_reason = "Planner model returned invalid or empty JSON."
            except Exception as exc:
                fallback_reason = redact_secrets(str(exc)[:160]) or "Planner request failed."
                note = f" (local planner fallback after error: {fallback_reason[:100]})"
        else:
            fallback_reason = "No Brain model configured."

        is_fallback = False
        omitted_tests_reason = ""
        if not parsed_rows:
            is_fallback = True
            if not fallback_reason:
                fallback_reason = "Planner model did not produce a valid plan."
            scoped_core = _scope_fallback_subtask(prompt, ctx_paths, files)
            test_cmd, test_label = _detect_test_cmd(cwd_path, venv_py)
            defaults: list[tuple[str, str, str, str, list[int]]] = [
                ("Core Implementation", "Implementer", scoped_core, "", []),
            ]
            if test_cmd:
                defaults.append(
                    ("Validation & Tests", "Verifier", f"Run and update {test_label} checks covering the implementation.", test_cmd, [0])
                )
            else:
                omitted_tests_reason = "Omitted 'Validation & Tests' agent: no test framework or test files detected in project."
                note = f"{note}; {omitted_tests_reason}".lstrip("; ")

            for idx, (title, role, sub, vcmd, dep_idxs) in enumerate(defaults[: max(1, len(agents))]):
                a = agents[idx]
                chosen = a.get("model") or "Auto"
                tfiles = list(a.get("target_files") or (ctx_paths if idx == 0 else []))
                deps = [agents[d]["id"] for d in dep_idxs if d < idx]
                parsed_rows.append({
                    "id": a["id"],
                    "title": title,
                    "role": role,
                    "tier": model_config.normalize_section_tier("fast"),
                    "agent_id": a["id"],
                    "model": chosen,
                    "resolved_model": model_config.resolve_auto_model(role, sub, idx, reasoning_depth=r_depth, suggested_sections=s_secs) if chosen == "Auto" else chosen,
                    "subtask": sub + (f"\nContext: {', '.join(ctx_paths)}" if ctx_paths and idx == 0 else ""),
                    "target_files": tfiles,
                    "context_files": ctx_paths,
                    "verify_cmd": vcmd,
                    "depends_on": deps,
                })
        # Guard against cyclic depends_on if model output referenced indices out of order
        row_deps = {r["agent_id"]: set(r.get("depends_on") or []) for r in parsed_rows if r.get("agent_id")}
        for r in parsed_rows:
            aid = r.get("agent_id")
            if not aid:
                continue
            clean_deps: list[str] = []
            for did in r.get("depends_on") or []:
                if did == aid or did in clean_deps:
                    continue
                seen_c, stack_c = set(), [did]
                creates_cycle = False
                while stack_c:
                    cur = stack_c.pop()
                    if cur == aid:
                        creates_cycle = True
                        break
                    if cur not in seen_c:
                        seen_c.add(cur)
                        stack_c.extend(row_deps.get(cur) or ())
                if not creates_cycle:
                    clean_deps.append(did)
            r["depends_on"] = clean_deps
            row_deps[aid] = set(clean_deps)

        verify_warnings = plan_engine.detect_plan_verify_dependencies(
            parsed_rows, agents=agents, cwd=cwd_path, auto_link=True
        )
        engine = f"Brain (model {brain_model or 'fake'})" if used_llm else "local fallback"
        return {
            "kind": "plan",
            "engine": engine,
            "is_fallback": is_fallback,
            "fallback_reason": fallback_reason if is_fallback else "",
            "omitted_tests_reason": omitted_tests_reason,
            "message": f"Planned {len(parsed_rows)} agent section(s){note}.",
            "rows": parsed_rows,
            "verify_warnings": verify_warnings,
            "context_stats": ctx_stats,
        }

    def _deterministic_review(self, comp_report: dict, prompt: str, agents: list[dict], model: str = "") -> dict:
        overall = comp_report.get("overall", "FAIL")
        mode = comp_report.get("mode", "split")
        summary = comp_report.get("summary") or ""
        cands = comp_report.get("candidates") or []
        conflicts = comp_report.get("conflicts") or []
        risks = comp_report.get("risks") or []

        retry_agent_id = None
        retry_reason = ""
        failing_cands = [
            c for c in cands
            if not c.get("verify_passed") and c.get("failure_kind") != "blocked_by_dependency"
        ]
        failing_cands.sort(key=lambda c: (int(c.get("attempts") or 1), 0 if c.get("failure_kind") else 1))
        if overall != "PASS" and failing_cands:
            fc = failing_cands[0]
            retry_agent_id = fc.get("agent_id")
            fk = fc.get("failure_kind") or ""
            if fk == "rate_limit":
                retry_reason = f"{fc.get('name')} hit rate limit (infra failure); retry or switch model."
            elif fk == "timeout":
                retry_reason = f"{fc.get('name')} timed out (infra failure); raise timeout or split task."
            else:
                retry_reason = f"{fc.get('name')} failed verification."

        if overall == "PASS":
            if mode == "race":
                win_id = comp_report.get("winner_id")
                w = next((c for c in cands if c.get("agent_id") == win_id), cands[0] if cands else {})
                prefix = "User selected via 'Use this one'" if comp_report.get("selected_by_user") else "Selected"
                reaction = f"Brain review PASS: {prefix} — {w.get('name')} ({w.get('model')}) (#{w.get('rank')}, score {w.get('score')}). Ready to review diff or Apply to workspace."
            else:
                reaction = f"Brain review PASS: {summary} Integrated diff is verified and ready to Apply."
        elif overall == "NEEDS ATTENTION":
            reaction = f"Brain review NEEDS ATTENTION: {summary}"
        else:
            reaction = (
                f"Brain review FAIL: Retry {failing_cands[0].get('name')} because {retry_reason}"
                if failing_cands
                else f"Brain review FAIL: {summary}"
            )

        lines = [
            f"# Final Output ({overall})",
            f"Goal: {prompt}",
            f"Mode: {mode.title()}",
            "",
            f"Verdict: {summary}",
            "",
        ]
        for c in cands:
            files = ", ".join(c.get("files") or []) or "none"
            tag = " [SELECTED BY USER]" if (comp_report.get("selected_by_user") and c.get("selected")) else (" [SELECTED]" if c.get("selected") else "")
            v_lbl = c.get("verify_status_label") or ("PASS" if c.get("verify_passed") else "FAIL")
            lines.append(
                f"- {c.get('name')}{tag} [{c.get('model') or 'Auto'}]: "
                f"{v_lbl} ({c.get('lines')}) | files: {files}"
            )
        if conflicts:
            lines.extend(["", "Conflicts:"] + [f"- {c['path']} ({'resolved' if c['resolved'] else 'UNRESOLVED'})" for c in conflicts])
        if risks:
            lines.extend(["", "Risks:"] + [f"- {r}" for r in risks])
        acc = comp_report.get("acceptance_criteria") or []
        unmet_criteria: list[str] = []
        if acc:
            lines.extend(["", "Acceptance Criteria:"])
            for c in acc:
                if overall == "PASS":
                    lines.append(f"- [MET] {c}")
                else:
                    unmet_criteria.append(c)
                    lines.append(f"- [UNMET] {c}")

        engine = f"Brain (model {model or 'fake'})"
        return {
            "ok": True,
            "error": "",
            "engine": engine,
            "reaction": redact_secrets(reaction),
            "final_text": redact_secrets("\n".join(lines)),
            "retry_agent_id": retry_agent_id,
            "retry_reason": redact_secrets(retry_reason),
            "retry_tier": "",
            "ignored_retry": None,
            "advisory_retry": None,
            "unmet_criteria": unmet_criteria,
        }

    def review(
        self,
        comp_report: dict,
        prompt: str,
        agents: list[dict],
        model: str,
        cwd: str = ".",
        context_items: list[dict] | None = None,
        timeout_override: int | None = None,
        approved_paid: set[str] | list[str] | None = None,
        prompt_fn: Callable[..., str] | None = None,
    ) -> dict:
        cfg = runner.load_config()
        brain_model = (model or "").strip() or cfg.get("tiers", {}).get("brain") or cfg.get("tiers", {}).get("reasoning") or ""
        active_prompt_fn = prompt_fn or self._prompt_fn
        if active_prompt_fn is None and os.environ.get("ORCH_FAKE") == "1":
            if os.environ.get("ORCH_FAKE_BRAIN_FAIL") == "1" or "[FAKE_BRAIN_FAIL]" in prompt:
                return {"ok": False, "error": "Fake Brain review failure (simulated)", "engine": f"Brain (model {brain_model or 'fake'})", "reaction": "", "final_text": "", "retry_agent_id": None, "retry_reason": "", "retry_tier": "", "ignored_retry": None}
            delay = float(os.environ.get("ORCH_FAKE_REVIEW_DELAY", "0.02"))
            if delay > 0:
                time.sleep(delay)
            return self._deterministic_review(comp_report, prompt, agents, model=brain_model)

        if not brain_model:
            return {"ok": False, "error": "No Brain model configured for Standalone review.", "engine": "local fallback", "reaction": "", "final_text": "", "retry_agent_id": None, "retry_reason": "", "ignored_retry": None}

        sel_note = ""
        if comp_report.get("selected_by_user") and comp_report.get("winner_id"):
            sel_note = f"\nUser explicitly selected candidate `{comp_report.get('winner_id')}` via 'Use this one'. Evaluate that choice.\n"
        acc = comp_report.get("acceptance_criteria") or []
        acc_note = ""
        if acc:
            acc_note = (
                "\nAcceptance criteria to check:\n"
                + "\n".join(f"- {c}" for c in acc)
                + "\nEvaluate the result against every criterion above. For any unmet criterion, include `UNMET_CRITERIA: <criterion>` line(s); otherwise state `All acceptance criteria met`.\n"
            )
        review_prompt = (
            "You are the Brain reviewer in agent-orch. Review this compact comp_report and produce a concise user-facing summary.\n"
            + sel_note
            + acc_note
            + f"comp_report:\n{json.dumps(comp_report, indent=2)}\n\n"
            + "Rules:\n"
            + "- For any candidate whose failure_kind is 'rate_limit' or 'timeout', treat it as an infrastructure/capacity failure: do NOT blame the agent's code for failed verification; recommend a retry, timeout raise, or model switch.\n"
            + "- Do NOT suggest retrying a candidate with failure_kind == 'blocked_by_dependency'; target the upstream failing dependency instead. Ignore RETRY_AGENT when overall == 'PASS'.\n"
            + "- If a specific agent should be retried, output ONE plain-text line at the end with NO markdown formatting (no ** or backticks):\n"
            + "  RETRY_AGENT: <agent_id> | <reason> | tier=<fast|reasoning|same>\n"
            + "  using an exact agent_id from candidates."
        )
        brain_t = int(timeout_override if (timeout_override is not None and int(timeout_override) > 0) else failover.resolve_timeouts(cfg).get("brain", 90))
        try:
            reply, used_brain, _ = failover.run_prompt_with_failover(
                review_prompt,
                cwd=cwd,
                model=brain_model,
                tier="brain",
                timeout=brain_t,
                call_fn=active_prompt_fn or runner.run_prompt,
                approved_paid=approved_paid,
                cfg=cfg,
            )
            brain_model = used_brain or brain_model
            reply = reply.strip()
            if not reply:
                return {
                    "ok": False,
                    "error": f"Brain model {brain_model} returned an empty review reply.",
                    "engine": f"Brain (model {brain_model})",
                    "reaction": "",
                    "final_text": "",
                    "retry_agent_id": None,
                    "retry_reason": "",
                    "retry_tier": "",
                    "ignored_retry": None,
                }
            valid_ids = {str(a.get("id")) for a in (agents or []) if a.get("id")}
            cand_id, cand_reason, cand_tier = parse_retry_agent_line(reply)
            retry_id, retry_reason, retry_tier, ignored_retry, advisory_retry = select_retry_target(
                cand_id, cand_reason, cand_tier, comp_report, valid_ids
            )
            unmet_criteria = [
                redact_secrets(um.strip())
                for um in re.findall(r"UNMET_CRITERIA:\s*(.+)", reply)
                if um.strip()
            ]
            body_lines = [
                ln.strip()
                for ln in reply.splitlines()
                if ln.strip()
                and not ln.strip().startswith("#")
                and not re.fullmatch(r"[*_`]*\s*(?:summary|overview|review)\s*:?[*_`]*", ln.strip(), re.I)
                and not re.fullmatch(r"[-*_]{3,}", ln.strip())
                and not ln.strip().upper().startswith(("RETRY_AGENT:", "UNMET_CRITERIA:"))
            ]
            summary_excerpt = " ".join(body_lines[:2]).strip()
            first_line = summary_excerpt or (comp_report.get("summary") or "Review complete.")
            return {
                "ok": True,
                "error": "",
                "engine": f"Brain (model {brain_model})",
                "reaction": redact_secrets(first_line[:320]),
                "final_text": redact_secrets(reply),
                "retry_agent_id": retry_id,
                "retry_reason": redact_secrets(retry_reason),
                "retry_tier": retry_tier,
                "ignored_retry": ignored_retry,
                "advisory_retry": advisory_retry,
                "unmet_criteria": unmet_criteria,
            }
        except Exception as exc:
            err = redact_secrets(str(exc) or "Brain review failed")
            return {"ok": False, "error": err, "engine": f"Brain (model {brain_model})", "reaction": "", "final_text": "", "retry_agent_id": None, "retry_reason": "", "retry_tier": "", "ignored_retry": None}

    def resolve_conflict(
        self,
        conflict: dict,
        prompt: str,
        model: str,
        cwd: str = ".",
        timeout_override: int | None = None,
        approved_paid: set[str] | list[str] | None = None,
        prompt_fn: Callable[..., str] | None = None,
    ) -> str:
        ver_a = conflict.get("version_a") or ""
        ver_b = conflict.get("version_b") or ""
        base = conflict.get("base") or ""
        active_prompt_fn = prompt_fn or self._prompt_fn
        if active_prompt_fn is None and os.environ.get("ORCH_FAKE") == "1":
            # Deterministic clean merge combining unique lines from A and B
            lines_a = ver_a.splitlines()
            lines_b = ver_b.splitlines()
            merged = list(lines_a)
            for ln in lines_b:
                if ln not in merged:
                    merged.append(ln)
            return "\n".join(merged) + ("\n" if merged else "")

        cfg = runner.load_config()
        brain_model = (model or "").strip() or cfg.get("tiers", {}).get("brain") or cfg.get("tiers", {}).get("reasoning") or ""
        if not brain_model:
            return ver_a
        merge_prompt = (
            f"Resolve the merge conflict in `{conflict.get('path')}` cleanly for goal: {prompt}\n"
            f"--- BASE ---\n{base[:2000]}\n"
            f"--- VERSION A ({conflict.get('agent_a_name')}) ---\n{ver_a[:3000]}\n"
            f"--- VERSION B ({conflict.get('agent_b_name')}) ---\n{ver_b[:3000]}\n"
            "Return ONLY the resolved file contents without markdown fences."
        )
        brain_t = int(timeout_override if (timeout_override is not None and int(timeout_override) > 0) else failover.resolve_timeouts(cfg).get("brain", 90))
        out, _, _ = failover.run_prompt_with_failover(
            merge_prompt,
            cwd=cwd,
            model=brain_model,
            tier="brain",
            timeout=brain_t,
            call_fn=active_prompt_fn or runner.run_prompt,
            approved_paid=approved_paid,
            cfg=cfg,
        )
        cleaned = re.sub(r"^```[a-zA-Z]*\n|\n```$", "", out.strip())
        return cleaned + ("\n" if cleaned and not cleaned.endswith("\n") else "")


class AntigravityBrainAdapter(BrainAdapter):
    """Bridges to verified local Antigravity ConversationService + MCP, falling back safely to Standalone."""

    name = "antigravity"

    def __init__(self, standalone: StandaloneBrainAdapter) -> None:
        self._standalone = standalone
        self.force_unlink = False
        self._last_verified_ts = 0.0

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

    def check_link(self, cwd: str, allow_cached: bool = False) -> dict:
        if self.force_unlink:
            self._last_verified_ts = 0.0
            return {"available": False, "mode": "standalone", "fallback": True, "last_verified_ts": 0.0, "reason": "Antigravity link disconnected"}

        if allow_cached and self._last_verified_ts and (time.time() - self._last_verified_ts) < LINK_TTL_SEC:
            return {
                "available": True,
                "mode": "handoff_only",
                "handoff_only": True,
                "fallback": False,
                "last_verified_ts": self._last_verified_ts,
                "reason": "Antigravity: handoff only (recent handshake; Plan & Review use selected Brain model)",
            }

        mcp_hb = Path(cwd).resolve() / ".agent-orch" / "mcp_heartbeat.json"
        mcp_recent = False
        if mcp_hb.is_file():
            try:
                hb = json.loads(mcp_hb.read_text(encoding="utf-8"))
                mcp_recent = (time.time() - float(hb.get("ts") or 0)) < 3600
            except (OSError, ValueError, TypeError):
                pass

        if os.environ.get("ORCH_FAKE") == "1":
            fake_link = os.environ.get("ORCH_FAKE_LINK", "")
            if fake_link == "ok":
                self._last_verified_ts = time.time()
                return {
                    "available": True,
                    "mode": "handoff_only",
                    "handoff_only": True,
                    "fallback": False,
                    "mcp_seen": mcp_recent,
                    "last_verified_ts": self._last_verified_ts,
                    "reason": "Antigravity: handoff only (fake)",
                }
            if fake_link != "real":
                self._last_verified_ts = 0.0
                return {"available": False, "mode": "standalone", "handoff_only": False, "fallback": True, "mcp_seen": mcp_recent, "last_verified_ts": 0.0, "reason": "Simulated Antigravity link unreachable" if fake_link == "fail" else "ORCH_FAKE standalone mode"}

        try:
            res = self._ls_call("ListConversations", {"pageSize": 1}, timeout=1.5)
            if not isinstance(res, dict) or not isinstance(res.get("conversations"), list):
                raise ValueError("ConversationService handshake returned unexpected payload")
            self._last_verified_ts = time.time()
            return {
                "available": True,
                "mode": "handoff_only",
                "handoff_only": True,
                "fallback": False,
                "mcp_seen": mcp_recent,
                "last_verified_ts": self._last_verified_ts,
                "reason": "Antigravity: handoff only (Plan & Review use selected Brain model)",
            }
        except Exception as exc:
            self._last_verified_ts = 0.0
            return {
                "available": False,
                "mode": "standalone",
                "handoff_only": False,
                "fallback": True,
                "mcp_seen": mcp_recent,
                "last_verified_ts": 0.0,
                "reason": redact_secrets(str(exc) or "Antigravity link unreachable"),
            }

    def handoff_conversation(self, title: str, state_package: dict) -> dict:
        summary_lines = [
            f"agent-orch workspace: {state_package.get('cwd', '')}",
            f"Goal: {state_package.get('prompt', '')}",
            f"Mode: {state_package.get('mode', 'split')}",
            f"Verdict: {state_package.get('verdict', 'Pending')}",
        ]
        if ctx := state_package.get("context_files"):
            summary_lines.append(f"Context: {', '.join(ctx)}")
        if report := state_package.get("comp_report"):
            summary_lines.append("comp_report:\n" + json.dumps(report, indent=2)[:2400])
        copyable = redact_secrets("\n".join(summary_lines))

        if self.force_unlink:
            return {"ok": False, "error": "Antigravity link disconnected; fell back to Standalone.", "copyable_summary": copyable}

        if os.environ.get("ORCH_FAKE") == "1":
            if os.environ.get("ORCH_FAKE_HANDOFF") == "fail":
                return {"ok": False, "error": "Simulated handoff failure", "copyable_summary": copyable}
            if os.environ.get("ORCH_FAKE_LINK") == "ok":
                return {
                    "ok": True,
                    "conversation_id": "fake-conv-001",
                    "engine": "Antigravity",
                    "message": "Sent to Antigravity; the reply appears in the IDE, not here.",
                    "copyable_summary": copyable,
                }

        payload = {"title": title[:80], "model": "flash", "tags": ["agent-orch"], "prompt": [{"text": copyable}]}
        if pid := os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip():
            payload["projectId"] = pid
        try:
            res = self._ls_call("CreateConversation", payload, timeout=3.0)
            cid = (res.get("conversation") or {}).get("id") or ""
            return {
                "ok": True,
                "conversation_id": cid,
                "engine": "Antigravity",
                "message": "Sent to Antigravity; the reply appears in the IDE, not here.",
                "copyable_summary": copyable,
            }
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(str(exc)), "copyable_summary": copyable}

    def plan_prompt(
        self,
        prompt: str,
        cwd: str,
        comp_mode: str,
        agents: list[dict],
        model: str,
        context_items: list[dict] | None = None,
        optimizer_hints: dict | None = None,
        timeout_override: int | None = None,
        approved_paid: set[str] | list[str] | None = None,
        prompt_fn: Callable[..., str] | None = None,
    ) -> dict:
        link = self.check_link(cwd)
        out = self._standalone.plan_prompt(
            prompt,
            cwd,
            comp_mode,
            agents,
            model,
            context_items=context_items,
            optimizer_hints=optimizer_hints,
            timeout_override=timeout_override,
            approved_paid=approved_paid,
            prompt_fn=prompt_fn,
        )
        out["link"] = link
        return out

    def review(
        self,
        comp_report: dict,
        prompt: str,
        agents: list[dict],
        model: str,
        cwd: str = ".",
        context_items: list[dict] | None = None,
        timeout_override: int | None = None,
        approved_paid: set[str] | list[str] | None = None,
        prompt_fn: Callable[..., str] | None = None,
    ) -> dict:
        # Phase 0 verified ConversationService does not return replies; keep link handoff-only and review via Standalone Brain model.
        link = self.check_link(cwd, allow_cached=True)
        out = self._standalone.review(
            comp_report,
            prompt,
            agents,
            model,
            cwd=cwd,
            context_items=context_items,
            timeout_override=timeout_override,
            approved_paid=approved_paid,
            prompt_fn=prompt_fn,
        )
        out["link"] = link
        return out

    def resolve_conflict(
        self,
        conflict: dict,
        prompt: str,
        model: str,
        cwd: str = ".",
        timeout_override: int | None = None,
        approved_paid: set[str] | list[str] | None = None,
        prompt_fn: Callable[..., str] | None = None,
    ) -> str:
        return self._standalone.resolve_conflict(
            conflict,
            prompt,
            model,
            cwd=cwd,
            timeout_override=timeout_override,
            approved_paid=approved_paid,
            prompt_fn=prompt_fn,
        )

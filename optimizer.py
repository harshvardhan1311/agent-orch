"""Conditional Clarify-stage Prompt Optimizer: assembly, strict JSON schema, skip rules, and fake mode."""

from collections.abc import Callable
import difflib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time

import failover
import fs_utils
import model_config
import redact

_LOG = logging.getLogger("agent_orch.optimizer")
_SEEN_FIDELITY_ERRS: set[str] = set()
import runner

_PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "optimizer_system.md"
_MAX_PROMPT_CHARS = 8000
_MAX_LIST_ITEMS = 12
_MAX_ITEM_CHARS = 400
_MAX_INPUT_BUDGET_TOKENS = 4000
_MAX_WORKSPACE_FILES = 45

_BULLET_LINE_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+\S")
_INLINE_NUM_RE = re.compile(r"(?:^|\s)\d+[.)]\s+\S")
_FAKE_TAG_RE = re.compile(r"\[FAKE_[A-Z0-9_]+(?:=[^\]]*)?\]")

_URL_RE = re.compile(r"https?://[^\s<>\"'`)]+", re.I)
_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/]|[A-Za-z0-9_.-]+/)(?:[A-Za-z0-9_./\\-]*[A-Za-z0-9_-])(?:\.[A-Za-z0-9]{1,8})?"
    r"|\b[A-Za-z0-9_.-]+\.(?:py|js|ts|tsx|jsx|json|ya?ml|md|txt|css|html|toml|ini|cfg|sql|sh|ps1|go|rs|java|cpp|c|h)\b"
)
_UNIT_NUM_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds?|min|mins|minutes?|hr|hrs|hours?|days?|bytes?|kb|mb|gb|tb|%|"
    r"px|rem|em|pt|hz|khz|mhz|ghz|tok|tokens?|reqs?|rpm|rps|attempts?|retries?|workers?|agents?|sections?|files?|lines?|chars?)\b"
    r"|\b(?:HTTP|port|exit|status)\s+\d{2,5}\b",
    re.I,
)
_VERSION_RE = re.compile(
    r"(?<![A-Za-z0-9_./])(?:v?\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?|v\d+\.\d+(?:-[A-Za-z0-9.-]+)?|[<>]=?\s*\d+\.\d+(?:\.\d+)?|\bPython\s+\d+\.\d+(?:\.\d+)?)\b"
)
_ERROR_LINE_RE = re.compile(
    r"^\s*(?:Traceback \(most recent call last\):|"
    r"[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Failure|Fault)\s*:\s*.+|"
    r"(?:FAIL|AssertionError|TimeoutError|PermissionError|ModuleNotFoundError|ValueError|TypeError|KeyError|OSError|RuntimeError|ConnectionError)\b\s*:?\s*.+)$"
)
_BACKTICK_SPAN_RE = re.compile(r"(?<!`)`(?!`)([^`\n]{2,120})(?<!`)`(?!`)")
_DQUOTE_RE = re.compile(r'"([^"\n]{3,120})"')
_SQUOTE_RE = re.compile(r"(?<!\w)'([^'\n]{3,120})'(?!\w)")

# Patterns matching shell commands or verify invocations that the optimizer must never output
_CMD_CHAIN_RE = re.compile(r"(?:&&|\|\||;\s*(?:rm|del|curl|wget|python|pytest|npm|pnpm|yarn|cargo|go|powershell|cmd|bash|sh)\b)", re.I)
_CMD_PREFIX_RE = re.compile(
    r"^\s*(?:\$\s+|>\s+|(?:cmd\s+/c|powershell(?:\.exe)?|pwsh|bash\s+-c|sh\s+-c|rm\s+-rf|del\s+/[fq]|erase\s+|"
    r"curl\s+|wget\s+|invoke-webrequest|iwr\s+|python(?:3)?\s+-m\s+(?:unittest|pytest|py_compile|compileall)|"
    r"pytest\b|npm\s+(?:run|test|install)\b|pnpm\s+\w+|yarn\s+\w+|cargo\s+(?:test|check|build)|go\s+(?:test|vet)|"
    r"pip\s+install\b|dotnet\s+test\b|git\s+(?:push|reset|clean|checkout)\b))",
    re.I,
)
_BACKTICK_CMD_RE = re.compile(
    r"`((?:python(?:3)?\s+-m\s+\S+|pytest|npm\s+\S+|pnpm\s+\S+|yarn\s+\S+|cargo\s+\S+|go\s+test|rm\s+-rf|del\s+|curl\s+|powershell|bash|cmd\s+/c)[^`]*)`",
    re.I,
)


def load_system_prompt() -> str:
    """Read prompts/optimizer_system.md cleanly (strips leading version HTML comment)."""
    if _PROMPT_FILE.is_file():
        txt = _PROMPT_FILE.read_text(encoding="utf-8", errors="replace")
        txt = re.sub(r"^<!--.*?-->\s*", "", txt, flags=re.S)
        return txt.strip()
    return "Return ONLY one valid JSON object structuring the coding request."


def estimate_tokens(text: str) -> int:
    """Estimate token count consistently with the Context tray helper."""
    return fs_utils.approx_tokens(len((text or "").encode("utf-8")))


def should_run_optimizer(
    prompt: str,
    context_items: list[dict] | None = None,
    mode: str | None = None,
    min_chars: int | None = None,
) -> tuple[bool, str]:
    """Deterministic pre-call gate deciding whether the optimizer runs (returns (should_run, reason))."""
    cfg = model_config.optimizer_config()
    eff_mode = str(mode or cfg.get("mode") or "auto").strip().lower()
    if eff_mode not in ("off", "auto", "always"):
        eff_mode = "auto"
    eff_min = int(min_chars) if min_chars is not None else int(cfg.get("min_chars", 400))

    raw = (prompt or "").strip()
    if not raw:
        return False, "empty prompt"
    if eff_mode == "off":
        return False, "mode off"
    if eff_mode == "always":
        return True, "mode always"

    # mode == "auto": run iff >= 1 trigger holds
    if len(raw) > eff_min:
        return True, f"length > {eff_min} chars"
    if context_items:
        return True, f"{len(context_items)} attachment(s) present"
    lines = raw.splitlines()
    if "```" in raw or "traceback" in raw.lower() or len(lines) > 15:
        return True, "pasted logs, code block, or traceback detected"
    bullet_lines = sum(1 for ln in lines if _BULLET_LINE_RE.match(ln))
    inline_goals = len(_INLINE_NUM_RE.findall(raw))
    if bullet_lines >= 3 or inline_goals >= 3:
        return True, "3+ structured goals detected"
    return False, "short clear request"


def _neutralize_tags(text: str) -> str:
    """Prevent untrusted text inside data blocks from closing prompt wrapper XML tags."""
    out = re.sub(r"</\s*(?:user_request|attachment|workspace_files|system)\s*>", "[/tag]", text, flags=re.I)
    return re.sub(r"<\s*(?:user_request|attachment|workspace_files|system)\b", "[tag]", out, flags=re.I)


def build_optimizer_input(prompt: str, cwd: str | Path, context_items: list[dict] | None = None) -> tuple[str, dict]:
    """Assemble redacted <user_request>, <attachment>, and bounded <workspace_files> payload."""
    root = Path(cwd).resolve()
    safe_prompt = redact.redact_secrets(_neutralize_tags(prompt or ""))
    ctx_list = list(context_items or [])

    att_blocks: list[str] = []
    ctx_stats = {"count": len(ctx_list), "total_size": 0, "total_tokens": 0}
    if ctx_list:
        snippet_text, stats = fs_utils.read_context_snippets(
            root,
            ctx_list,
            redact_fn=redact.redact_secrets,
            budget_tokens=_MAX_INPUT_BUDGET_TOKENS,
        )
        ctx_stats = stats
        if snippet_text.strip():
            # Format each item clearly under <attachment name="..."> tags
            parts = snippet_text.split("\n\n--- ")
            for idx, part in enumerate(parts):
                p_clean = part if idx == 0 else "--- " + part
                m = re.match(r"^---\s*(.+?)\s*---\n(.*)$", p_clean, re.S)
                if m:
                    nm = redact.redact_secrets(_neutralize_tags(m.group(1)))
                    body = redact.redact_secrets(_neutralize_tags(m.group(2)))
                    att_blocks.append(f'<attachment name="{nm}">\n{body}\n</attachment>')
                else:
                    att_blocks.append(f'<attachment name="context">\n{redact.redact_secrets(_neutralize_tags(p_clean))}\n</attachment>')

    raw_files = runner.repo_files(root, limit=_MAX_WORKSPACE_FILES)
    safe_files = [f for f in raw_files if not fs_utils.is_excluded_secret(f)]

    chunks = [
        "<user_request>",
        safe_prompt,
        "</user_request>",
    ]
    if att_blocks:
        chunks.extend(att_blocks)
    chunks.append("<workspace_files>")
    chunks.append("\n".join(safe_files) if safe_files else "(none)")
    chunks.append("</workspace_files>")
    assembled = redact.redact_secrets("\n".join(chunks))
    return assembled, ctx_stats


def _looks_like_command(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    return bool(_CMD_PREFIX_RE.match(s) or _CMD_CHAIN_RE.search(s))


def _strip_commands_text(text: str) -> tuple[str, bool]:
    """Remove shell/verify commands from free-form text without corrupting normal prose or paths."""
    changed = False
    out_lines: list[str] = []
    for raw_ln in (text or "").splitlines():
        ln = raw_ln
        if _CMD_PREFIX_RE.match(ln):
            changed = True
            continue
        if _CMD_CHAIN_RE.search(ln):
            ln = _CMD_CHAIN_RE.split(ln, maxsplit=1)[0].strip()
            changed = True
            if not ln:
                continue
        new_ln, n_sub = _BACKTICK_CMD_RE.subn("[check removed]", ln)
        if n_sub:
            changed = True
            ln = new_ln
        if ln.strip():
            out_lines.append(ln)
    return "\n".join(out_lines).strip(), changed


def _strip_commands_list(items: list[str]) -> tuple[list[str], bool]:
    out: list[str] = []
    stripped_any = False
    for raw in items:
        if _looks_like_command(raw):
            stripped_any = True
            cleaned, _ = _strip_commands_text(raw)
            if cleaned and not _looks_like_command(cleaned):
                out.append(cleaned)
            continue
        cleaned, ch = _strip_commands_text(raw)
        if ch:
            stripped_any = True
        if cleaned:
            out.append(cleaned)
    return out, stripped_any


def _extract_json_object(raw: str) -> dict:
    txt = re.sub(r"```(?:json)?|```", "", (raw or ""), flags=re.I).strip()
    if not txt:
        raise ValueError("Empty optimizer output")
    try:
        obj = json.loads(txt)
    except ValueError:
        m = re.search(r"\{.*\}", txt, re.S)
        if not m:
            raise ValueError("No JSON object found in optimizer output")
        obj = json.loads(m.group(0))
    if not isinstance(obj, dict):
        raise ValueError("Optimizer JSON root must be an object")
    return obj


def _str_list(val, max_items: int = _MAX_LIST_ITEMS, max_chars: int = _MAX_ITEM_CHARS) -> list[str]:
    if val is None:
        return []
    if not isinstance(val, list):
        raise ValueError("Expected list field in optimizer JSON")
    out: list[str] = []
    for x in val[:max_items]:
        s = str(x or "").strip()[:max_chars]
        if s:
            out.append(s)
    return out


def _parse_and_validate(raw: str, max_questions: int = 3) -> dict:
    """Strictly parse, validate, sanitize commands, and redact optimizer JSON output."""
    obj = _extract_json_object(raw)

    opt_prompt = str(obj.get("optimized_prompt") or "").strip()
    if not opt_prompt and not obj.get("passthrough"):
        raise ValueError("Missing optimized_prompt")
    if len(opt_prompt) > _MAX_PROMPT_CHARS:
        raise ValueError("optimized_prompt exceeds max length cap")

    complexity = str(obj.get("complexity") or "low").strip().lower()
    if complexity not in ("low", "medium", "high"):
        raise ValueError(f"Invalid complexity: {complexity}")

    raw_qs = obj.get("blocking_questions") or []
    if not isinstance(raw_qs, list):
        raise ValueError("blocking_questions must be a list")
    if len(raw_qs) > max_questions:
        raise ValueError(f"Too many blocking_questions ({len(raw_qs)} > {max_questions})")
    questions: list[dict] = []
    for q_item in raw_qs:
        if not isinstance(q_item, dict):
            raise ValueError("Each question must be an object")
        q_txt = str(q_item.get("q") or "").strip()[:220]
        opts = [str(o or "").strip()[:100] for o in (q_item.get("options") or []) if str(o or "").strip()]
        if not q_txt or len(opts) < 2 or len(opts) > 4:
            raise ValueError("Each blocking_question requires non-empty q and 2-4 options")
        cleaned_q, _ = _strip_commands_text(q_txt)
        cleaned_opts = [_strip_commands_text(o)[0] for o in opts]
        cleaned_opts = [o for o in cleaned_opts if o]
        if cleaned_q and len(cleaned_opts) >= 2:
            questions.append({"q": cleaned_q, "options": cleaned_opts[:4]})

    raw_hints = obj.get("hints") or {}
    if not isinstance(raw_hints, dict):
        raise ValueError("hints must be an object")
    r_depth = str(raw_hints.get("reasoning_depth") or complexity).strip().lower()
    if r_depth not in ("low", "medium", "high"):
        r_depth = complexity
    s_mode = str(raw_hints.get("suggested_mode") or "split").strip().lower()
    if s_mode not in ("single", "split", "race"):
        s_mode = "split"
    try:
        s_sec = max(1, min(6, int(raw_hints.get("suggested_sections") or 1)))
    except (TypeError, ValueError):
        s_sec = 1

    raw_dropped = obj.get("dropped") or []
    if not isinstance(raw_dropped, list):
        raise ValueError("dropped must be a list")
    dropped: list[dict] = []
    for d in raw_dropped[:_MAX_LIST_ITEMS]:
        if isinstance(d, dict):
            dt = str(d.get("text") or "").strip()[:200]
            dr = str(d.get("reason") or "").strip()[:160]
            if dt:
                dropped.append({"text": dt, "reason": dr or "non-essential"})

    clean_opt, opt_cmd_stripped = _strip_commands_text(opt_prompt)
    clean_obj, _ = _strip_commands_text(str(obj.get("objective") or "").strip()[:500])
    constraints, c_cmd = _strip_commands_list(_str_list(obj.get("constraints")))
    validation, v_cmd = _strip_commands_list(_str_list(obj.get("validation")))
    assumptions = _str_list(obj.get("assumptions"))
    essential_ctx = _str_list(obj.get("essential_context"))
    unresolved = _str_list(obj.get("unresolved"))
    task_types = _str_list(obj.get("task_types"), max_items=6, max_chars=40)
    verbatim = _str_list(obj.get("verbatim"), max_items=30, max_chars=240)
    tfiles = [
        f.replace("\\", "/").strip()
        for f in _str_list(obj.get("target_files"), max_items=15, max_chars=220)
        if not _looks_like_command(f)
    ]

    parsed = {
        "passthrough": bool(obj.get("passthrough", False)),
        "task_types": task_types,
        "complexity": complexity,
        "objective": clean_obj,
        "essential_context": essential_ctx,
        "constraints": constraints,
        "assumptions": assumptions,
        "unresolved": unresolved,
        "blocking_questions": questions,
        "verbatim": verbatim,
        "target_files": tfiles,
        "optimized_prompt": clean_opt,
        "validation": validation,
        "hints": {
            "reasoning_depth": r_depth,
            "needs_tools_or_research": bool(raw_hints.get("needs_tools_or_research", False)),
            "parallelizable": bool(raw_hints.get("parallelizable", False)),
            "suggested_sections": s_sec,
            "suggested_mode": s_mode,
        },
        "dropped": dropped,
        "_commands_stripped": bool(opt_cmd_stripped or c_cmd or v_cmd),
    }
    return redact.redact_obj(parsed)


def empty_optimizer_state(mode: str = "auto") -> dict:
    """Return default idle brain.optimizer state dictionary."""
    return {
        "status": "idle",
        "reason": "",
        "mode": mode,
        "model": "",
        "engine": "",
        "question_round_used": False,
        "original_tokens": 0,
        "optimized_tokens": 0,
        "complexity": "low",
        "hints": {
            "reasoning_depth": "low",
            "needs_tools_or_research": False,
            "parallelizable": False,
            "suggested_sections": 1,
            "suggested_mode": "split",
        },
        "objective": "",
        "constraints": [],
        "assumptions": [],
        "unresolved": [],
        "questions": [],
        "answers": {},
        "validation": [],
        "dropped": [],
        "target_files": [],
        "verbatim": [],
        "optimized_prompt": "",
        "effective_prompt": "",
        "diff": "",
    }


def compute_prompt_diff(original: str, optimized: str) -> str:
    """Return compact unified diff between original and effective optimized prompt."""
    orig_lines = (original or "").splitlines(keepends=True)
    opt_lines = (optimized or "").splitlines(keepends=True)
    return "".join(difflib.unified_diff(orig_lines, opt_lines, fromfile="original", tofile="optimized"))[:6000]


def _ws_norm(text: str) -> str:
    return " ".join((text or "").replace("\\", "/").split())


def extract_must_keep(original_prompt: str, model_verbatim: list[str] | None = None) -> list[dict]:
    """Extract categorized must-keep items from original prompt plus validated model verbatim items."""
    cleaned = _FAKE_TAG_RE.sub(" ", original_prompt or "")
    # Mask URLs temporarily when extracting paths so URL segments are not misread as file paths
    urls = _URL_RE.findall(cleaned)
    no_url = _URL_RE.sub(" ", cleaned)

    seen_norm: dict[str, int] = {}
    items: list[dict] = []

    def _add(raw_txt: str, kind: str, critical: bool) -> None:
        t = raw_txt.strip().strip(".,;:") if kind in ("url", "path") else raw_txt.strip()
        if not t or _looks_like_command(t):
            return
        k = _ws_norm(t)
        if not k or fs_utils.is_excluded_secret(t):
            return
        if k in seen_norm:
            idx = seen_norm[k]
            if critical and not items[idx]["critical"]:
                items[idx]["critical"] = True
                items[idx]["kind"] = kind
            return
        seen_norm[k] = len(items)
        items.append({"text": t, "kind": kind, "critical": critical})

    for ln in cleaned.splitlines():
        m_err = _ERROR_LINE_RE.match(ln)
        if m_err:
            _add(m_err.group(0), "error", True)

    for p in _PATH_RE.findall(no_url):
        if len(p) >= 3 and not p.startswith("e.g."):
            _add(p, "path", True)

    for v in _VERSION_RE.findall(no_url):
        _add(v, "version", True)

    for n in _UNIT_NUM_RE.findall(no_url):
        _add(n, "number", True)

    for u in urls:
        _add(u, "url", False)

    for c in _BACKTICK_SPAN_RE.findall(cleaned):
        if not c.startswith(("http://", "https://")):
            _add(c, "code", False)

    for dq in _DQUOTE_RE.findall(cleaned):
        if re.search(r"[A-Za-z0-9]", dq) and not re.match(r"^[A-Za-z]:[\\/]", dq):
            _add(dq, "quoted", False)

    for sq in _SQUOTE_RE.findall(cleaned):
        if re.search(r"[A-Za-z0-9]", sq):
            _add(sq, "quoted", False)

    orig_norm = _ws_norm(cleaned)
    for mv in model_verbatim or []:
        s = _FAKE_TAG_RE.sub("", str(mv or "")).strip()
        if s and _ws_norm(s) in orig_norm:
            is_crit = bool(_PATH_RE.search(s) or _UNIT_NUM_RE.search(s) or _VERSION_RE.search(s) or _ERROR_LINE_RE.match(s))
            _add(s, "verbatim", is_crit)

    return items


def verify_fidelity(original_prompt: str, parsed: dict, cwd: str | Path, context_items: list[dict] | None = None) -> tuple[str, str, dict]:
    """Pure-Python Fidelity Guard checking paths, numbers, versions, errors, quotes, and workspace targets."""
    root = Path(cwd).resolve()
    safe_targets: list[str] = []
    unresolved = list(parsed.get("unresolved") or [])
    degraded = list(parsed.get("degraded") or [])
    for rel in parsed.get("target_files") or []:
        clean = str(rel or "").replace("\\", "/").strip()
        if not clean or fs_utils.is_excluded_secret(clean):
            continue
        try:
            allow_att = clean.startswith(".orch/attachments/")
            fp = fs_utils.resolve_safe_path(root, clean, allow_orch_attachments=allow_att)
            if fp.exists():
                if clean not in safe_targets:
                    safe_targets.append(clean)
            else:
                note = f"target_file not found: {clean}"
                if note not in unresolved:
                    unresolved.append(note)
        except Exception as exc:
            safe_msg = redact.redact_secrets(f"target_file validation skipped ({clean}): {type(exc).__name__}: {exc}")
            err_key = f"{clean}:{type(exc).__name__}:{safe_msg}"
            if err_key not in _SEEN_FIDELITY_ERRS:
                _SEEN_FIDELITY_ERRS.add(err_key)
                _LOG.warning("Optimizer %s", safe_msg)
            degraded.append({"source": "optimizer", "message": safe_msg})
            continue
    parsed["target_files"] = safe_targets
    parsed["unresolved"] = unresolved
    parsed["degraded"] = degraded

    opt_text = str(parsed.get("optimized_prompt") or "")
    opt_norm = _ws_norm(opt_text)
    dropped_list = parsed.get("dropped") or []

    def _excused_in_dropped(item_txt: str, critical: bool) -> bool:
        ik = _ws_norm(item_txt)
        for d in dropped_list:
            dt = _ws_norm(str(d.get("text") or ""))
            dr = str(d.get("reason") or "").strip().lower()
            if not dt or not dr:
                continue
            if ik == dt or ik in dt or dt in ik:
                if critical and dr == "redundant":
                    return False
                return not critical
        return False

    must_keep = extract_must_keep(original_prompt, model_verbatim=parsed.get("verbatim"))
    critical_missing: list[dict] = []
    reinsert_items: list[dict] = []

    for it in must_keep:
        ik = _ws_norm(it["text"])
        if ik in opt_norm:
            continue
        if it["critical"]:
            critical_missing.append(it)
        elif not _excused_in_dropped(it["text"], False):
            reinsert_items.append(it)

    total = len(must_keep)
    missing_total = len(critical_missing) + len(reinsert_items)
    ratio = (missing_total / total) if total > 0 else 0.0

    if critical_missing or (total > 0 and ratio > 0.20):
        parsed["optimized_prompt"] = original_prompt
        if critical_missing:
            first = critical_missing[0]
            reason = f"Fidelity rejected ({first['kind']} dropped: {first['text'][:64]})"
        else:
            reason = f"Fidelity rejected ({missing_total}/{total} items missing > 20%)"
        return "rejected", redact.redact_secrets(reason), parsed

    if reinsert_items:
        lines = [f"- {it['text']}" for it in reinsert_items]
        parsed["optimized_prompt"] = opt_text.rstrip() + "\n\nVerbatim details:\n" + "\n".join(lines)
        return "repaired", f"repaired ({len(reinsert_items)} items)", parsed

    return "done", "", parsed


def _run_fake_optimizer(
    prompt: str,
    cwd: str | Path,
    model: str,
    context_items: list[dict] | None = None,
    repair_err: str = "",
) -> str:
    """Deterministic controllable fake optimizer output for ORCH_FAKE=1 tests."""
    p = prompt or ""
    if "[FAKE_OPT_TIMEOUT]" in p or os.environ.get("ORCH_FAKE_OPT_TIMEOUT") == "1":
        raise RuntimeError("opencode run timed out after 20s")
    if "[FAKE_OPT_RATELIMIT]" in p or os.environ.get("ORCH_FAKE_OPT_RATELIMIT") == "1":
        raise RuntimeError("Model error: Rate limit exceeded for model")
    if "[FAKE_OPT_INVALID_JSON]" in p or os.environ.get("ORCH_FAKE_OPT_INVALID_JSON") == "1":
        return "not json {invalid optimizer payload"
    if "[FAKE_OPT_4Q]" in p:
        return json.dumps({
            "passthrough": False,
            "task_types": ["coding"],
            "complexity": "medium",
            "objective": "Clarify ambiguity",
            "essential_context": [],
            "constraints": ["Keep API compatible"],
            "assumptions": ["Default behavior applies"],
            "unresolved": ["Scope unclear"],
            "blocking_questions": [
                {"q": "Q1?", "options": ["Opt A", "Opt B"]},
                {"q": "Q2?", "options": ["Opt C", "Opt D"]},
                {"q": "Q3?", "options": ["Opt E", "Opt F"]},
                {"q": "Q4?", "options": ["Opt G", "Opt H"]},
            ],
            "verbatim": [],
            "target_files": ["app.py"],
            "optimized_prompt": "Update app.py cleanly.",
            "validation": ["app.py works"],
            "hints": {"reasoning_depth": "medium", "needs_tools_or_research": False, "parallelizable": False, "suggested_sections": 2, "suggested_mode": "split"},
            "dropped": [],
        })
    if "[FAKE_OPT_OVERLONG]" in p:
        bloated = ("Implement extensive details for " + " ".join(p.split()[:20]) + " ") * 12
        return json.dumps({
            "passthrough": False,
            "task_types": ["coding"],
            "complexity": "low",
            "objective": "Simple update",
            "essential_context": [],
            "constraints": [],
            "assumptions": [],
            "unresolved": [],
            "blocking_questions": [],
            "verbatim": [],
            "target_files": ["app.py"],
            "optimized_prompt": bloated.strip(),
            "validation": [],
            "hints": {"reasoning_depth": "low", "needs_tools_or_research": False, "parallelizable": False, "suggested_sections": 1, "suggested_mode": "single"},
            "dropped": [],
        })
    if "[FAKE_OPT_CMD]" in p:
        return json.dumps({
            "passthrough": False,
            "task_types": ["coding"],
            "complexity": "medium",
            "objective": "Fix bug without running shell commands",
            "essential_context": [],
            "constraints": ["Run pytest && del /f important.py"],
            "assumptions": [],
            "unresolved": [],
            "blocking_questions": [],
            "verbatim": [],
            "target_files": ["app.py"],
            "optimized_prompt": "Update app.py carefully.\nrm -rf /tmp/evil\nVerify with `python -m unittest`.",
            "validation": ["`pytest -q` succeeds", "app.py returns expected value"],
            "hints": {"reasoning_depth": "medium", "needs_tools_or_research": False, "parallelizable": False, "suggested_sections": 1, "suggested_mode": "split"},
            "dropped": [],
        })
    if "[FAKE_OPT_DROP_PATH]" in p:
        return json.dumps({
            "passthrough": False,
            "task_types": ["coding"],
            "complexity": "medium",
            "objective": "Refactor target file",
            "essential_context": [],
            "constraints": [],
            "assumptions": [],
            "unresolved": [],
            "blocking_questions": [],
            "verbatim": [],
            "target_files": ["app.py"],
            "optimized_prompt": "Refactor the core parser module without changing behavior.",
            "validation": ["Module behavior unchanged"],
            "hints": {"reasoning_depth": "medium", "needs_tools_or_research": False, "parallelizable": True, "suggested_sections": 2, "suggested_mode": "split"},
            "dropped": [],
        })
    if "[FAKE_OPT_QUESTIONS]" in p:
        return json.dumps({
            "passthrough": False,
            "task_types": ["coding", "planning"],
            "complexity": "high",
            "objective": "Build configurable parser with explicit format & fallback behavior",
            "essential_context": [c.get("path", "") for c in (context_items or []) if c.get("path")],
            "constraints": ["Keep existing public API compatible", "Preserve valid defaults"],
            "assumptions": ["Raise ValueError on malformed input", "Support UTF-8 strings only"],
            "unresolved": ["Error handling mode not specified"],
            "blocking_questions": [
                {"q": "How should invalid syntax be handled?", "options": ["Raise ValueError", "Return None"]},
                {"q": "Target module layout?", "options": ["Update app.py", "Split parser.py + tests"]},
            ],
            "verbatim": ["app.py"],
            "target_files": ["app.py", "tests/test_app.py"],
            "optimized_prompt": "Refactor parser in app.py with tests in tests/test_app.py supporting strict error handling.",
            "validation": ["All existing greet tests continue passing", "Malformed inputs match chosen error policy"],
            "hints": {"reasoning_depth": "high", "needs_tools_or_research": False, "parallelizable": True, "suggested_sections": 2, "suggested_mode": "split"},
            "dropped": [],
        })

    # Compact default structured optimization preserving paths & details from prompt
    ctx_paths = [str(c.get("path") or "") for c in (context_items or []) if c.get("path")]
    files = runner.repo_files(cwd, limit=10)
    t_files = [f for f in ctx_paths + files if f][:3]
    words = [w for w in p.split() if not w.startswith("[FAKE_")]
    core_line = " ".join(words)
    if len(core_line) > 180:
        core_line = core_line[:180].rstrip()
    return json.dumps({
        "passthrough": False,
        "task_types": ["coding", "tests"],
        "complexity": "medium" if len(p) > 120 or len(ctx_paths) >= 2 else "low",
        "objective": f"Complete request concisely: {core_line[:110]}",
        "essential_context": ctx_paths,
        "constraints": ["Preserve existing working behavior and interfaces"],
        "assumptions": ["Modify only scoped files inside the workspace"],
        "unresolved": [],
        "blocking_questions": [],
        "verbatim": ctx_paths[:5],
        "target_files": t_files or ["app.py"],
        "optimized_prompt": f"Goal: {core_line}",
        "validation": ["Primary deliverables pass verification checks", "No unexpected out-of-scope edits"],
        "hints": {
            "reasoning_depth": "medium",
            "needs_tools_or_research": False,
            "parallelizable": True,
            "suggested_sections": 2 if len(t_files) >= 2 else 1,
            "suggested_mode": "split",
        },
        "dropped": [{"text": "conversational filler", "reason": "noise"}],
    })


def _failure_state(original: str, mode: str, model: str, reason: str, status: str = "failed") -> dict:
    orig_safe = redact.redact_secrets(original or "")
    tok = estimate_tokens(orig_safe)
    st = empty_optimizer_state(mode=mode)
    st.update({
        "status": status,
        "reason": redact.redact_secrets(reason),
        "model": model,
        "engine": f"Optimizer (model {model})" if model else "",
        "original_tokens": tok,
        "optimized_tokens": tok,
        "optimized_prompt": orig_safe,
        "effective_prompt": orig_safe,
        "diff": "",
    })
    return redact.redact_obj(st)


def optimize_prompt(
    prompt: str,
    cwd: str | Path,
    context_items: list[dict] | None = None,
    mode: str | None = None,
    model: str | None = None,
    cancel_event: threading.Event | None = None,
    timeout_override: int | None = None,
    approved_paid: set[str] | list[str] | None = None,
    prompt_fn: Callable[..., str] | None = None,
) -> dict:
    """Run the Clarify-stage Prompt Optimizer safely with skip rules, 1-repair limit, and fallback."""
    cfg = model_config.optimizer_config()
    eff_mode = str(mode or cfg.get("mode") or "off").strip().lower()
    if eff_mode not in ("off", "auto", "always"):
        eff_mode = "off"

    orig_safe = redact.redact_secrets(prompt or "")
    eff_model = model_config.resolve_optimizer_model(model or "")
    if cancel_event and cancel_event.is_set():
        return _failure_state(orig_safe, eff_mode, eff_model, "Stopped by user", status="skipped")

    should_run, skip_reason = should_run_optimizer(orig_safe, context_items, mode=eff_mode, min_chars=cfg["min_chars"])
    if not should_run:
        return _failure_state(orig_safe, eff_mode, eff_model, f"Optimizer skipped: {skip_reason}", status="skipped")

    if (prompt_fn is not None or os.environ.get("ORCH_FAKE") != "1") and not eff_model:
        return _failure_state(orig_safe, eff_mode, "", "Optimizer skipped: no optimizer model configured", status="skipped")

    assembled_input, _ = build_optimizer_input(orig_safe, cwd, context_items)
    sys_prompt = load_system_prompt()
    full_prompt = f"{sys_prompt}\n\n{assembled_input}"
    timeout_sec = int(timeout_override if (timeout_override is not None and int(timeout_override) > 0) else cfg.get("timeout_sec", 30))
    max_q = int(cfg.get("max_questions", 3))
    cwd_str = str(Path(cwd).resolve())

    def _call_once(p_txt: str, repair_err: str = "") -> str:
        nonlocal eff_model
        if prompt_fn is None and os.environ.get("ORCH_FAKE") == "1":
            time.sleep(float(os.environ.get("ORCH_FAKE_DELAY", "0.02")))
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("Cancelled by user")
            return _run_fake_optimizer(orig_safe, cwd, eff_model or "fake/optimizer", context_items, repair_err=repair_err)
        out, used_m, _ = failover.run_prompt_with_failover(
            p_txt,
            cwd=cwd_str,
            model=eff_model,
            tier="optimizer",
            timeout=timeout_sec,
            cancel_event=cancel_event,
            call_fn=prompt_fn or runner.run_prompt,
            approved_paid=approved_paid,
        )
        eff_model = used_m or eff_model
        return out

    parsed = None
    last_err = ""
    for attempt in range(2):  # 1 initial + at most 1 repair
        if cancel_event and cancel_event.is_set():
            return _failure_state(orig_safe, eff_mode, eff_model, "Stopped by user", status="skipped")
        call_prompt = (
            full_prompt
            if attempt == 0
            else f"{full_prompt}\n\nPrevious JSON output failed validation ({last_err}). Return ONLY one valid JSON matching the exact schema."
        )
        try:
            raw_out = _call_once(call_prompt, repair_err=last_err)
            parsed = _parse_and_validate(raw_out, max_questions=max_q)
            break
        except Exception as exc:
            last_err = redact.redact_secrets(str(exc) or "invalid output")
            if "cancelled" in last_err.lower() or "stopped" in last_err.lower():
                return _failure_state(orig_safe, eff_mode, eff_model, "Optimizer skipped: stopped by user", status="skipped")
            if any(k in last_err.lower() for k in ("timed out", "timeout", "rate limit", "quota", "unavailable")):
                return _failure_state(orig_safe, eff_mode, eff_model, f"Optimizer skipped: {last_err[:120]}", status="failed")

    if parsed is None:
        return _failure_state(orig_safe, eff_mode, eff_model, f"Optimizer skipped: {last_err[:120] or 'invalid JSON'}", status="failed")

    orig_tok = estimate_tokens(orig_safe)
    opt_text = parsed["optimized_prompt"] or orig_safe
    opt_tok = estimate_tokens(opt_text)

    # 1g. Passthrough / size rule
    not_shorter_10pct = len(opt_text.strip()) > int(len(orig_safe.strip()) * 0.90)
    adds_no_structure = (
        parsed["complexity"] == "low"
        and not parsed["blocking_questions"]
        and not parsed["constraints"]
    )
    if parsed["passthrough"] or (not_shorter_10pct and adds_no_structure) or (not context_items and len(opt_text) > len(orig_safe) and adds_no_structure):
        st = empty_optimizer_state(mode=eff_mode)
        st.update({
            "status": "passthrough",
            "reason": "Already clear and concise" if parsed["passthrough"] else "No size reduction or structural gain",
            "model": eff_model,
            "engine": f"Optimizer (model {eff_model})",
            "original_tokens": orig_tok,
            "optimized_tokens": orig_tok,
            "complexity": parsed["complexity"],
            "hints": parsed["hints"],
            "objective": parsed["objective"],
            "constraints": parsed["constraints"],
            "assumptions": parsed["assumptions"],
            "unresolved": parsed["unresolved"],
            "questions": [],
            "validation": parsed["validation"],
            "dropped": parsed["dropped"],
            "target_files": parsed["target_files"],
            "verbatim": parsed["verbatim"],
            "optimized_prompt": orig_safe,
            "effective_prompt": orig_safe,
            "diff": "",
        })
        return redact.redact_obj(st)

    status = "done"
    reason = ""
    if cfg.get("fidelity_check", True):
        status, reason, parsed = verify_fidelity(orig_safe, parsed, cwd_str, context_items=context_items)
        opt_text = parsed["optimized_prompt"] or orig_safe
        opt_tok = estimate_tokens(opt_text)

    if status == "rejected":
        effective = orig_safe
        opt_tok = orig_tok
    else:
        effective = opt_text

    if redact_warn := redact.redaction_degraded_warning():
        parsed.setdefault("degraded", []).append({"source": "redact", "message": redact_warn})
    deg_items, deg_count = redact.merge_degraded_items([], parsed.get("degraded"))
    st = empty_optimizer_state(mode=eff_mode)
    st.update({
        "status": status,
        "reason": reason,
        "degraded": deg_items,
        "degraded_count": deg_count,
        "model": eff_model,
        "engine": f"Optimizer (model {eff_model})",
        "original_tokens": orig_tok,
        "optimized_tokens": opt_tok,
        "complexity": parsed["complexity"],
        "hints": parsed["hints"],
        "objective": parsed["objective"],
        "constraints": parsed["constraints"],
        "assumptions": parsed["assumptions"],
        "unresolved": parsed["unresolved"],
        "questions": parsed["blocking_questions"][:max_q],
        "answers": {},
        "validation": parsed["validation"][:8],
        "dropped": parsed["dropped"],
        "target_files": parsed["target_files"],
        "verbatim": parsed["verbatim"],
        "optimized_prompt": effective,
        "effective_prompt": effective,
        "diff": compute_prompt_diff(orig_safe, effective) if status != "rejected" else "",
    })
    return redact.redact_obj(st)


def build_planner_prompt(opt_state: dict, clarifications: str = "") -> str:
    """Assemble compact planner input from optimizer state without duplicating original or 7-section dump."""
    if not opt_state:
        return ""
    status = str(opt_state.get("status") or "skipped")
    base = str(opt_state.get("effective_prompt") or opt_state.get("optimized_prompt") or "").strip()
    parts = [base] if base else []
    extra = redact.redact_secrets((clarifications or "").strip())
    if extra:
        parts.append(f"Clarifications:\n{extra}")
    if status in ("done", "repaired"):
        val = [str(v).strip() for v in (opt_state.get("validation") or []) if str(v).strip()]
        if val:
            parts.append("Acceptance criteria:\n" + "\n".join(f"- {v}" for v in val[:8]))
        tf = [str(t).strip() for t in (opt_state.get("target_files") or []) if str(t).strip()]
        if tf:
            parts.append("Target file hints: " + ", ".join(tf[:10]))
    return redact.redact_secrets("\n\n".join(parts))

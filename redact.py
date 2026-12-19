"""Centralized secret redaction across logs, diffs, SSE payloads, Brain messages, and API errors."""

import logging
import os
from pathlib import Path
import re
import threading
from typing import Any
import yaml

_LOG = logging.getLogger("agent_orch.redact")
_CFG_LOCK = threading.Lock()
_SEEN_CFG_ERRS: set[str] = set()
_REDACT_DEGRADED: str = ""

DEFAULT_SECRET_ENV_NAMES: tuple[str, ...] = (
    "ANTIGRAVITY_CSRF_TOKEN",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
    "NVIDIA_API_KEY",
    "MINIMAX_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENCODE_API_KEY",
    "DEEPSEEK_API_KEY",
    "HF_TOKEN",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
)

_TOKEN_RE = re.compile(
    r"("
    r"AIza[0-9A-Za-z_-]{20,}"
    r"|sk-(?:proj-|ant-|live-|test-)?[0-9A-Za-z_-]{16,}"
    r"|nvapi-[0-9A-Za-z_-]{16,}"
    r"|Bearer\s+[0-9A-Za-z._~+/=-]+"
    r"|(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{20,}"
    r"|github_pat_[0-9A-Za-z_]{20,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r")"
)

_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_PEM_HEAD_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[^\r\n]*")

# Mask KEY=/TOKEN=/PASSWORD=/SECRET= assignments (e.g. API_KEY=..., DB_PASSWORD="...")
_ASSIGN_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:KEY|TOKEN|PASSWORD|PASSWD|SECRET))\s*([=:])\s*"
    r"(?!\[REDACTED\])"
    r"(?:([\"'])(?!\[REDACTED\])([^\"'\r\n]{1,})\3|([^\s\"'`,;()\r\n]{3,}))"
)


_CFG_CACHE: tuple[int, int, tuple[str, ...]] = (-1, -1, DEFAULT_SECRET_ENV_NAMES)
_RUNTIME_LOCK = threading.Lock()
_RUNTIME_SECRETS: list[str] = []


def register_runtime_secret(secret: str) -> None:
    """Register an ephemeral per-launch secret (e.g. X-Orch-Token) with redact_secrets."""
    s = str(secret or "").strip()
    if len(s) < 8:
        return
    with _RUNTIME_LOCK:
        if s in _RUNTIME_SECRETS:
            _RUNTIME_SECRETS.remove(s)
        _RUNTIME_SECRETS.append(s)
        if len(_RUNTIME_SECRETS) > 64:
            del _RUNTIME_SECRETS[:-64]


def clear_runtime_secrets() -> None:
    with _RUNTIME_LOCK:
        _RUNTIME_SECRETS.clear()


def _conservative_mask(raw: str) -> str:
    secrets = []
    for k in DEFAULT_SECRET_ENV_NAMES:
        v = os.environ.get(k, "").strip()
        if len(v) > 4:
            secrets.append(v)
    return _mask_with_secrets(raw, secrets)


def _config_file_path() -> Path:
    return Path(__file__).resolve().parent / "config.yaml"


def _record_cfg_degraded(reason: str) -> None:
    global _REDACT_DEGRADED
    safe = _conservative_mask(reason)[:240]
    _REDACT_DEGRADED = safe
    if safe not in _SEEN_CFG_ERRS:
        _SEEN_CFG_ERRS.add(safe)
        _LOG.warning("Secret redaction config failed; using conservative defaults (fail-closed): %s", safe)


def redaction_degraded_warning() -> str:
    """Return active redacted warning if redaction config failed to load, else empty string."""
    _passthrough_env_names()
    with _CFG_LOCK:
        return _REDACT_DEGRADED


def merge_degraded_items(existing: list | None, additions: list | None) -> tuple[list[dict], int]:
    """Normalize, redact, and deduplicate {source, message} degraded entries."""
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for raw in list(existing or []) + list(additions or []):
        if isinstance(raw, dict):
            src = str(raw.get("source") or "system").strip() or "system"
            msg = redact_secrets(str(raw.get("message") or raw.get("reason") or "")).strip()
        else:
            src = "system"
            msg = redact_secrets(str(raw or "")).strip()
        if not msg:
            continue
        key = (src, msg)
        if key not in seen:
            seen.add(key)
            out.append({"source": src, "message": msg[:240]})
    return out[-30:], len(out[-30:])


def sync_state_degraded(state: dict, extra: list | None = None) -> tuple[list[dict], int]:
    """Update state['degraded'] and state['degraded_count'] including any active redaction degradation."""
    add = list(extra or [])
    if rw := redaction_degraded_warning():
        add.append({"source": "redact", "message": rw})
    items, count = merge_degraded_items(state.get("degraded"), add)
    state["degraded"] = items
    state["degraded_count"] = count
    return items, count


def _passthrough_env_names() -> tuple[str, ...]:
    global _CFG_CACHE, _REDACT_DEGRADED
    cfg_path = _config_file_path()
    with _CFG_LOCK:
        try:
            st = cfg_path.stat()
            mtime, size = st.st_mtime_ns, st.st_size
        except OSError as exc:
            _record_cfg_degraded(f"Cannot stat config.yaml ({type(exc).__name__}: {exc})")
            return DEFAULT_SECRET_ENV_NAMES
        if _CFG_CACHE[0] == mtime and _CFG_CACHE[1] == size and not _REDACT_DEGRADED:
            return _CFG_CACHE[2]
        try:
            cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
            if cfg is None:
                cfg = {}
            if not isinstance(cfg, dict):
                raise ValueError(f"config.yaml root must be a mapping, got {type(cfg).__name__}")
            merged = list(DEFAULT_SECRET_ENV_NAMES)
            for name in cfg.get("env_passthrough") or []:
                s = str(name or "").strip()
                if s and s not in merged:
                    merged.append(s)
            _REDACT_DEGRADED = ""
            _CFG_CACHE = (mtime, size, tuple(merged))
            return _CFG_CACHE[2]
        except Exception as exc:
            _record_cfg_degraded(f"Unreadable or corrupt config.yaml ({type(exc).__name__}: {exc})")
            _CFG_CACHE = (mtime, size, DEFAULT_SECRET_ENV_NAMES)
            return DEFAULT_SECRET_ENV_NAMES


def _passthrough_env_values() -> list[str]:
    vals: list[str] = []
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if len(csrf) > 4:
        vals.append(csrf)
    for name in _passthrough_env_names():
        v = os.environ.get(name, "").strip()
        if len(v) > 4:
            vals.append(v)
    return vals


def _scrub_assign(match: re.Match) -> str:
    key = match.group(1)
    sep = match.group(2)
    quote = match.group(3)
    val = match.group(4) if quote else match.group(5)
    low_val = (val or "").strip().lower()
    if not low_val or low_val in ("none", "null", "true", "false", "auto", "off", "on", "idle", "[redacted]"):
        return match.group(0)
    if low_val.startswith(("self.", "os.environ", "cfg.", "config.")):
        return match.group(0)
    if quote:
        return f"{key}{sep}{quote}[REDACTED]{quote}"
    return f"{key}{sep}[REDACTED]"


def _mask_with_secrets(text: str | None, secrets: list[str]) -> str:
    if not text:
        return ""
    s = str(text)
    if "-----BEGIN" in s:
        s = _PEM_BLOCK_RE.sub("[REDACTED PRIVATE KEY]", s)
        s = _PEM_HEAD_RE.sub("[REDACTED PRIVATE KEY]", s)
    s = _TOKEN_RE.sub("[REDACTED]", s)
    if "=" in s or ":" in s:
        s = _ASSIGN_RE.sub(_scrub_assign, s)
    for sec in secrets:
        if sec in s:
            s = s.replace(sec, "[REDACTED]")
    return s


def _all_secrets(extra_secrets: list[str] | None = None) -> list[str]:
    secrets = _passthrough_env_values()
    with _RUNTIME_LOCK:
        secrets.extend(_RUNTIME_SECRETS)
    if extra_secrets:
        secrets.extend(str(s) for s in extra_secrets if s and len(str(s)) > 4)
    return secrets


def redact_secrets(text: str | None, extra_secrets: list[str] | None = None) -> str:
    """Mask known API keys, cloud keys, private key blocks, secret assignments, and CSRF tokens."""
    if not text:
        return ""
    return _mask_with_secrets(text, _all_secrets(extra_secrets))


def _redact_obj_fast(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        return _mask_with_secrets(value, secrets)
    if isinstance(value, list):
        return [_redact_obj_fast(item, secrets) for item in value]
    if isinstance(value, tuple):
        return [_redact_obj_fast(item, secrets) for item in value]
    if isinstance(value, dict):
        return {k: _redact_obj_fast(v, secrets) for k, v in value.items()}
    return value


def redact_obj(value: Any, extra_secrets: list[str] | None = None) -> Any:
    """Recursively redact every string leaf inside a JSON-compatible object."""
    return _redact_obj_fast(value, _all_secrets(extra_secrets))

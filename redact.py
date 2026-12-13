"""Centralized secret redaction across logs, diffs, SSE payloads, Brain messages, and API errors."""

import os
from pathlib import Path
import re
from typing import Any
import yaml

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


_CFG_CACHE: tuple[int, int, tuple[str, ...]] = (-1, -1, ())


def _passthrough_env_names() -> tuple[str, ...]:
    global _CFG_CACHE
    cfg_path = Path(__file__).resolve().parent / "config.yaml"
    try:
        st = cfg_path.stat()
        mtime, size = st.st_mtime_ns, st.st_size
    except OSError:
        return ()
    if _CFG_CACHE[0] == mtime and _CFG_CACHE[1] == size:
        return _CFG_CACHE[2]
    names: list[str] = []
    try:
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        names = [str(name) for name in (cfg.get("env_passthrough") or []) if name]
    except Exception:
        names = []
    _CFG_CACHE = (mtime, size, tuple(names))
    return _CFG_CACHE[2]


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

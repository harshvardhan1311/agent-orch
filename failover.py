"""Model error classification, per-model cooldowns, failover chains, paid-provider guard, and concurrency caps."""

from contextlib import contextmanager
import os
import re
import threading
import time
from typing import Callable

import redact
import runner

_LOCK = threading.Lock()
_CONC_CV = threading.Condition(threading.Lock())

# model_id -> (unblock_monotonic, kind, reason)
_COOLDOWNS: dict[str, tuple[float, str, str]] = {}

# Concurrency tracking: counts of active calls per model_id and per provider
_ACTIVE_BY_MODEL: dict[str, int] = {}
_ACTIVE_BY_PROVIDER: dict[str, int] = {}
_LAST_START_MONO: float = 0.0

_RETRY_AFTER_RE = re.compile(
    r"(?:retry(?:ing)?(?:\s+after|\s+in)?|wait)\s*[:=]?\s*(\d+)\s*(s|sec|secs|seconds|m|min|mins|minutes|h|hr|hrs|hours)?\b",
    re.I,
)
_RATE_LIMIT_RE = re.compile(
    r"(rate[-_\s]*limit(?:ed|s|ing)?(?:\s+exceeded)?|too many requests|req(?:uests?)?(?:\s+per|\s*/\s*)min(?:ute)?|free[-\s]*(?:tier|usage)\s+.*?\blimit\b|usage\s+limit(?:\s+reached|\s+exceeded)?|quota(?:\s+exceeded)?|resource[_\s-]*exhausted|http\s*429|\b429\b)",
    re.I,
)
_AUTH_RE = re.compile(
    r"(invalid api key|incorrect api key|unauthorized|authentication failed|permission denied|http\s*401|http\s*403|\b401\b|\b403\b)",
    re.I,
)
_NOT_FOUND_RE = re.compile(
    r"(model not found|model_not_found|is no longer available|does not exist|unknown model|no such model)",
    re.I,
)
_OVERLOADED_RE = re.compile(
    r"(overloaded|server is busy|capacity exceeded|temporarily unavailable|service unavailable|http\s*503|http\s*529|\b529\b)",
    re.I,
)

DEFAULT_TIMEOUTS = {"fast": 240, "reasoning": 900, "brain": 90, "optimizer": 30}
DEFAULT_IDLE_TIMEOUT = 120
DEFAULT_PAID_PROVIDERS = ("anthropic", "openai")
DEFAULT_CHAINS = {
    "fast": [
        "google/gemini-3.5-flash-lite",
        "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
        "google/gemini-3-flash-preview",
        "google/gemini-flash-latest",
        "google/gemini-flash-lite-latest",
        "ollama/qwen3.5:9b",
    ],
    "reasoning": [
        "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "nvidia/mistralai/mistral-large-4-1t-a52b",
        "opencode/big-pickle",
    ],
    "brain": [
        "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
        "google/gemini-3-flash-preview",
        "opencode/big-pickle",
    ],
    "optimizer": [
        "google/gemini-3.5-flash-lite",
        "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
    ],
}


def provider_of(model_id: str) -> str:
    m = (model_id or "").strip()
    if "/" not in m:
        return ""
    return m.split("/", 1)[0].strip().lower()


def resolve_timeouts(cfg: dict | None = None, overrides: dict | None = None) -> dict:
    """Return validated tier timeouts, legacy default, and idle_timeout_sec."""
    c = cfg if cfg is not None else runner.load_config()
    raw_t = c.get("timeouts") if isinstance(c.get("timeouts"), dict) else {}
    ovr = overrides if isinstance(overrides, dict) else {}
    legacy = int(c.get("timeout_sec", 240) or 240)

    def _clamp(val, default_v: int, lo: int = 3, hi: int = 3600) -> int:
        try:
            n = int(val)
        except (TypeError, ValueError):
            n = default_v
        return max(lo, min(hi, n))

    out = {}
    for k, dv in DEFAULT_TIMEOUTS.items():
        base_v = raw_t.get(k, legacy if k == "fast" and "timeout_sec" in c and k not in raw_t else dv)
        if k in ovr and ovr[k] is not None:
            base_v = ovr[k]
        out[k] = _clamp(base_v, dv)

    idle_raw = ovr.get("idle_timeout_sec") if ovr.get("idle_timeout_sec") is not None else c.get("idle_timeout_sec", DEFAULT_IDLE_TIMEOUT)
    out["idle_timeout_sec"] = _clamp(idle_raw, DEFAULT_IDLE_TIMEOUT, lo=0, hi=1800)
    out["default"] = _clamp(legacy, 240)
    return out


def validate_timeout_override(val) -> int | None:
    """Validate optional per-agent timeout override (None or 5..3600 seconds)."""
    if val is None or val == "" or str(val).strip().lower() == "default":
        return None
    try:
        n = int(val)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid timeout override: {val!r}")
    if n < 5 or n > 3600:
        raise ValueError("Timeout override must be between 5 and 3600 seconds")
    return n


def resume_partial_policy(cfg: dict | None = None, override: str | None = None) -> str:
    c = cfg if cfg is not None else runner.load_config()
    val = str(override if override is not None else (c.get("resume_partial") or "ask")).strip().lower()
    return val if val in ("ask", "never", "auto") else "ask"


def parse_retry_after(text: str) -> int | None:
    """Extract Retry-After duration in seconds from provider error output."""
    if not text:
        return None
    m = _RETRY_AFTER_RE.search(text)
    if not m:
        return None
    num = int(m.group(1))
    unit = (m.group(2) or "s").lower()
    if unit.startswith("h"):
        return num * 3600
    if unit.startswith("m"):
        return num * 60
    return num


def classify_error(text: str = "", status: str = "", verify_exit_code: int | None = None) -> dict:
    """Classify a worker/model outcome into rate_limit|timeout|idle_timeout|auth|model_not_found|overloaded|verify_failed|stopped|other."""
    st = (status or "").strip().lower()
    txt = redact.redact_secrets(text or "")
    low = txt.lower()

    if st == "stopped" or "stopped by user" in low or "cancelled by user" in low:
        return {"kind": "stopped", "retry_after_sec": None, "infra": False, "reason": "Stopped by user"}
    if st == "idle_timeout" or "idle timeout" in low or "no worker output for" in low:
        return {"kind": "idle_timeout", "retry_after_sec": None, "infra": True, "reason": txt.strip() or "Idle timeout"}
    if st == "timeout" or "timed out" in low or "\ntimeout" in f"\n{low}":
        return {"kind": "timeout", "retry_after_sec": None, "infra": True, "reason": txt.strip() or "Timed out"}
    if _RATE_LIMIT_RE.search(txt):
        ra = parse_retry_after(txt)
        return {"kind": "rate_limit", "retry_after_sec": ra, "infra": True, "reason": txt.strip() or "Rate limit exceeded"}
    if _NOT_FOUND_RE.search(txt):
        return {"kind": "model_not_found", "retry_after_sec": None, "infra": True, "reason": txt.strip() or "Model not found"}
    if _AUTH_RE.search(txt):
        return {"kind": "auth", "retry_after_sec": None, "infra": True, "reason": txt.strip() or "Authentication failed"}
    if _OVERLOADED_RE.search(txt):
        ra = parse_retry_after(txt)
        return {"kind": "overloaded", "retry_after_sec": ra, "infra": True, "reason": txt.strip() or "Provider overloaded"}
    if verify_exit_code is not None and verify_exit_code != 0:
        return {"kind": "verify_failed", "retry_after_sec": None, "infra": False, "reason": txt.strip() or f"Verify exited {verify_exit_code}"}
    return {"kind": "other", "retry_after_sec": None, "infra": False, "reason": txt.strip() or f"Status {st or 'fail'}"}


def mark_cooldown(model_id: str, kind: str, retry_after_sec: int | None = None, reason: str = "") -> float:
    """Put a model on cooldown and return cooldown seconds applied."""
    m = (model_id or "").strip()
    if not m:
        return 0.0
    if kind == "rate_limit":
        secs = float(max(5, min(600, retry_after_sec if retry_after_sec is not None else 45)))
    elif kind == "overloaded":
        secs = float(max(5, min(120, retry_after_sec if retry_after_sec is not None else 30)))
    elif kind in ("auth", "model_not_found"):
        secs = 300.0
    elif kind in ("timeout", "idle_timeout"):
        secs = 20.0
    else:
        secs = 15.0
    until = time.monotonic() + secs
    with _LOCK:
        prev = _COOLDOWNS.get(m)
        if not prev or until > prev[0]:
            _COOLDOWNS[m] = (until, kind, redact.redact_secrets(reason)[:200])
    return secs


def cooldown_info(model_id: str) -> tuple[bool, float, str]:
    m = (model_id or "").strip()
    if not m:
        return False, 0.0, ""
    now = time.monotonic()
    with _LOCK:
        entry = _COOLDOWNS.get(m)
        if not entry:
            return False, 0.0, ""
        rem = entry[0] - now
        if rem <= 0:
            _COOLDOWNS.pop(m, None)
            return False, 0.0, ""
        return True, round(rem, 1), entry[1]


def clear_cooldowns() -> None:
    with _LOCK:
        _COOLDOWNS.clear()


def all_cooldowns() -> dict[str, dict]:
    now = time.monotonic()
    out: dict[str, dict] = {}
    with _LOCK:
        for m, (until, kind, reason) in list(_COOLDOWNS.items()):
            rem = until - now
            if rem <= 0:
                _COOLDOWNS.pop(m, None)
            else:
                out[m] = {"remaining_sec": round(rem, 1), "kind": kind, "reason": reason}
    return out


def is_paid_model(model_id: str, cfg: dict | None = None) -> bool:
    c = cfg if cfg is not None else runner.load_config()
    if not c.get("paid_provider_confirm", True):
        return False
    paid_list = {str(p).strip().lower() for p in (c.get("paid_providers") or DEFAULT_PAID_PROVIDERS) if str(p).strip()}
    prov = provider_of(model_id)
    return prov in paid_list


def get_chain(tier: str, cfg: dict | None = None) -> list[str]:
    """Build ordered deduplicated model chain for tier from config.yaml."""
    c = cfg if cfg is not None else runner.load_config()
    t = (tier or "fast").strip().lower()
    if t not in ("fast", "reasoning", "brain", "optimizer"):
        t = "fast"
    chains_cfg = c.get("chains") if isinstance(c.get("chains"), dict) else {}
    tiers_cfg = c.get("tiers") or {}
    presets_cfg = c.get("model_presets") or {}

    merged: list[str] = []
    sources: list[list[str]] = [
        list(chains_cfg.get(t) or []),
        [str(tiers_cfg.get(t) or "")],
        list(presets_cfg.get(t if t != "optimizer" else "fast") or []),
        list(DEFAULT_CHAINS.get(t) or []),
    ]
    for src in sources:
        for raw in src:
            m = str(raw or "").strip()
            if m and m not in merged:
                merged.append(m)
    return merged


def get_retry_config(cfg: dict | None = None) -> dict:
    """Return validated retry policy settings from config.yaml."""
    c = cfg if cfg is not None else runner.load_config()
    raw = c.get("retry") if isinstance(c.get("retry"), dict) else {}
    bk = raw.get("backoff") if isinstance(raw.get("backoff"), dict) else {}
    rl = raw.get("rate_limit") if isinstance(raw.get("rate_limit"), dict) else {}
    to = raw.get("timeout") if isinstance(raw.get("timeout"), dict) else {}
    bd = raw.get("brain_driven") if isinstance(raw.get("brain_driven"), dict) else {}
    legacy_max = int(c.get("max_retries", 2) or 2)
    return {
        "auto": bool(raw.get("auto", True)),
        "max_attempts_per_agent": max(1, min(10, int(raw.get("max_attempts_per_agent", 3) or 3))),
        "max_retries_per_run": max(0, min(50, int(raw.get("max_retries_per_run", 8) if "max_retries_per_run" in raw else 8))),
        "backoff": {
            "base_sec": max(0.0, float(bk.get("base_sec", 5) if "base_sec" in bk else 5)),
            "max_sec": max(0.5, float(bk.get("max_sec", 60) if "max_sec" in bk else 60)),
        },
        "rate_limit": {
            "prefer_switch": bool(rl.get("prefer_switch", True)),
            "wait_if_no_alternative_max_sec": max(0, min(600, int(rl.get("wait_if_no_alternative_max_sec", 120) if "wait_if_no_alternative_max_sec" in rl else 120))),
        },
        "timeout": {
            "retries": max(0, min(5, int(to.get("retries", 1) if "retries" in to else 1))),
            "timeout_multiplier": max(1.0, min(4.0, float(to.get("timeout_multiplier", 1.5) or 1.5))),
            "switch_model": bool(to.get("switch_model", True)),
        },
        "brain_driven": {
            "enabled": bool(bd.get("enabled", False)),
            "max": max(0, min(10, int(bd.get("max", legacy_max) if "max" in bd else legacy_max))),
        },
    }


def get_concurrency_config(cfg: dict | None = None) -> dict:
    c = cfg if cfg is not None else runner.load_config()
    raw = c.get("concurrency") if isinstance(c.get("concurrency"), dict) else {}
    return {
        "max_concurrent_per_model": max(1, int(raw.get("max_concurrent_per_model", 1) or 1)),
        "max_concurrent_per_provider": max(1, int(raw.get("max_concurrent_per_provider", 2) or 2)),
        "limited_models": [str(m).strip() for m in (raw.get("limited_models") or []) if str(m).strip()],
        "stagger_sec": max(0.0, float(raw.get("stagger_sec", 0.35 if os.environ.get("ORCH_FAKE") != "1" else 0.0))),
    }


def active_providers_snapshot() -> dict[str, int]:
    with _CONC_CV:
        return dict(_ACTIVE_BY_PROVIDER)


def active_models_snapshot() -> dict[str, int]:
    with _CONC_CV:
        return dict(_ACTIVE_BY_MODEL)


@contextmanager
def acquire_model_slot(
    model_id: str,
    cfg: dict | None = None,
    cancel_event: threading.Event | None = None,
):
    """Enforce per-model (esp. limited_models) and per-provider concurrency caps + stagger across worker/Brain/optimizer."""
    m = (model_id or "").strip()
    prov = provider_of(m)
    cc = get_concurrency_config(cfg)
    model_cap = 1 if (m in cc["limited_models"]) else cc["max_concurrent_per_model"]
    prov_cap = cc["max_concurrent_per_provider"]
    stagger = cc["stagger_sec"]
    acquired = False

    global _LAST_START_MONO
    with _CONC_CV:
        while True:
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("Cancelled by user")
            m_cnt = _ACTIVE_BY_MODEL.get(m, 0) if m else 0
            p_cnt = _ACTIVE_BY_PROVIDER.get(prov, 0) if prov else 0
            since_last = time.monotonic() - _LAST_START_MONO
            need_stagger = stagger > 0 and since_last < stagger
            m_ok = (not m) or (m_cnt < model_cap)
            p_ok = (not prov) or (p_cnt < prov_cap)
            if m_ok and p_ok and not need_stagger:
                if m:
                    _ACTIVE_BY_MODEL[m] = m_cnt + 1
                if prov:
                    _ACTIVE_BY_PROVIDER[prov] = p_cnt + 1
                _LAST_START_MONO = time.monotonic()
                acquired = True
                break
            wait_t = max(0.05, stagger - since_last) if (m_ok and p_ok and need_stagger) else 0.25
            _CONC_CV.wait(timeout=wait_t)
    try:
        yield
    finally:
        if acquired:
            with _CONC_CV:
                if m:
                    cur_m = _ACTIVE_BY_MODEL.get(m, 1) - 1
                    if cur_m <= 0:
                        _ACTIVE_BY_MODEL.pop(m, None)
                    else:
                        _ACTIVE_BY_MODEL[m] = cur_m
                if prov:
                    cur_p = _ACTIVE_BY_PROVIDER.get(prov, 1) - 1
                    if cur_p <= 0:
                        _ACTIVE_BY_PROVIDER.pop(prov, None)
                    else:
                        _ACTIVE_BY_PROVIDER[prov] = cur_p
                _CONC_CV.notify_all()


def next_healthy_model(
    tier: str,
    current_model: str = "",
    exclude: set[str] | list[str] | None = None,
    prefer_different_provider: bool = True,
    approved_paid: set[str] | list[str] | None = None,
    allow_paid: bool = False,
    cfg: dict | None = None,
    avoid_providers: set[str] | list[str] | None = None,
) -> tuple[str | None, dict]:
    """Select next healthy non-cooldown model in tier chain; respects paid-provider confirmation & active providers."""
    c = cfg if cfg is not None else runner.load_config()
    excl = {str(x).strip() for x in (exclude or []) if str(x).strip()}
    if current_model:
        excl.add(current_model.strip())
    paid_ok = {str(p).strip().lower() for p in (approved_paid or []) if str(p).strip()}
    avoid_p = {str(p).strip().lower() for p in (avoid_providers or []) if str(p).strip()}
    chain = get_chain(tier, c)
    busy_provs = active_providers_snapshot()

    cands_diff_prov: list[str] = []
    cands_same_prov: list[str] = []
    blocked_paid: list[str] = []
    cooling: list[dict] = []

    for m in chain:
        if m in excl:
            continue
        if not allow_paid and is_paid_model(m, c) and provider_of(m) not in paid_ok:
            blocked_paid.append(m)
            continue
        in_cd, rem, cd_kind = cooldown_info(m)
        if in_cd:
            cooling.append({"model": m, "remaining_sec": rem, "kind": cd_kind})
            continue
        prov = provider_of(m)
        if prefer_different_provider and prov and busy_provs.get(prov, 0) == 0 and prov not in avoid_p:
            cands_diff_prov.append(m)
        else:
            cands_same_prov.append(m)

    picked = cands_diff_prov[0] if cands_diff_prov else (cands_same_prov[0] if cands_same_prov else None)
    return picked, {
        "blocked_paid": blocked_paid,
        "cooling": cooling,
        "chain": chain,
    }


def run_prompt_with_failover(
    prompt: str,
    cwd: str,
    model: str,
    tier: str = "brain",
    timeout: int | None = None,
    cancel_event: threading.Event | None = None,
    call_fn: Callable[..., str] | None = None,
    approved_paid: set[str] | list[str] | None = None,
    cfg: dict | None = None,
) -> tuple[str, str, list[dict]]:
    """Call prompt runner using tier timeout and chain failover on infra errors (rate_limit/timeout/auth/overloaded)."""
    c = cfg if cfg is not None else runner.load_config()
    t_cfg = resolve_timeouts(c)
    eff_timeout = int(timeout if timeout is not None else t_cfg.get(tier, t_cfg["brain"]))
    idle_cap = int(t_cfg.get("idle_timeout_sec", 120))
    fn = call_fn or runner.run_prompt

    chain = get_chain(tier, c)
    first = (model or "").strip() or (chain[0] if chain else "")
    ordered: list[str] = [first] if first else []
    for m in chain:
        if m not in ordered:
            ordered.append(m)

    paid_ok = {str(p).strip().lower() for p in (approved_paid or []) if str(p).strip()}
    tried: set[str] = set()
    attempts: list[dict] = []
    last_exc: Exception | None = None

    cur: str | None = ordered[0] if ordered else ""
    max_hops = max(1, min(4, len(ordered) + 1))

    for _ in range(max_hops):
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("Cancelled by user")
        if not cur:
            break
        if cur != first and is_paid_model(cur, c) and provider_of(cur) not in paid_ok:
            # Never silently escalate to paid provider on failover without explicit confirmation
            tried.add(cur)
            cur, _ = next_healthy_model(tier, exclude=tried, approved_paid=paid_ok, cfg=c)
            continue

        tried.add(cur)
        t0 = time.monotonic()
        try:
            with acquire_model_slot(cur, cfg=c, cancel_event=cancel_event):
                try:
                    out = fn(prompt, cwd=cwd, model=cur, timeout=eff_timeout, cancel_event=cancel_event, idle_timeout_sec=idle_cap)
                except TypeError:
                    out = fn(prompt, cwd=cwd, model=cur, timeout=eff_timeout, cancel_event=cancel_event)
            attempts.append({"model": cur, "status": "ok", "duration_sec": round(time.monotonic() - t0, 2)})
            return out, cur, attempts
        except Exception as exc:
            last_exc = exc
            cls = classify_error(str(exc))
            attempts.append({
                "model": cur,
                "status": "fail",
                "kind": cls["kind"],
                "reason": cls["reason"][:160],
                "duration_sec": round(time.monotonic() - t0, 2),
            })
            if not cls["infra"]:
                raise
            mark_cooldown(cur, cls["kind"], cls["retry_after_sec"], reason=cls["reason"])
            nxt, _ = next_healthy_model(tier, exclude=tried, approved_paid=paid_ok, cfg=c)
            if not nxt:
                raise
            cur = nxt

    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"No healthy model available for tier={tier}")

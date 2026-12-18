"""Model catalog discovery, disk caching, Auto selection, and tier persistence."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
import yaml

import failover
import runner
import safety

_LOCK = threading.Lock()
_CACHED_MODELS: list[str] = []
_CACHE_TTL_SEC = 600
DEFAULT_AUTO_EXCLUDE_SUBSTRINGS: tuple[str, ...] = ("-free", "3.8-flash", "2.5-flash-lite")


def auto_exclude_substrings(cfg: dict | None = None) -> tuple[str, ...]:
    """Return configured Auto-model exclusion substrings, falling back to safe defaults."""
    c = cfg if cfg is not None else runner.load_config()
    presets = c.get("model_presets") if isinstance(c.get("model_presets"), dict) else {}
    raw = presets.get("auto_exclude_substrings")
    if isinstance(raw, list):
        items = tuple(str(x).strip() for x in raw if str(x).strip())
        return items
    return DEFAULT_AUTO_EXCLUDE_SUBSTRINGS


def tier_sources(base_cfg: dict | None = None, over_cfg: dict | None = None) -> dict[str, str]:
    """Map each configured tier key to 'UI override' (overrides.yaml) or 'config.yaml'."""
    base = base_cfg if base_cfg is not None else runner.load_base_config()
    over = over_cfg if over_cfg is not None else runner.load_overrides()
    base_tiers = base.get("tiers") if isinstance(base.get("tiers"), dict) else {}
    over_tiers = over.get("tiers") if isinstance(over.get("tiers"), dict) else {}
    keys = ["brain", "fast", "reasoning", "optimizer"]
    for k in list(base_tiers.keys()) + list(over_tiers.keys()):
        if k not in keys:
            keys.append(k)
    return {k: ("UI override" if (k in over_tiers and str(over_tiers[k]).strip()) else "config.yaml") for k in keys}


def _cache_file() -> Path:
    return Path(__file__).resolve().parent / ".agent-orch" / "models_cache.json"


def _preset_models(cfg: dict) -> list[str]:
    presets = cfg.get("model_presets") or {}
    merged: list[str] = []
    for group in ("brain", "fast", "reasoning"):
        for m in presets.get(group) or []:
            if m and m not in merged:
                merged.append(m)
    return merged


def _load_disk_cache() -> list[str]:
    p = _cache_file()
    if not p.is_file():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        models = data.get("models") or []
        ts = float(data.get("ts") or 0)
        if isinstance(models, list) and models and (time.time() - ts) < _CACHE_TTL_SEC:
            return [str(m) for m in models if "/" in str(m)]
    except (OSError, ValueError, TypeError):
        pass
    return []


def _save_disk_cache(models: list[str]) -> None:
    p = _cache_file()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"ts": time.time(), "models": models}), encoding="utf-8")
    except OSError:
        pass


def discover_models(refresh: bool = False) -> list[str]:
    """Return provider/model IDs from `opencode models`, cached in RAM and disk."""
    global _CACHED_MODELS
    if not refresh:
        if _CACHED_MODELS:
            return list(_CACHED_MODELS)
        disk = _load_disk_cache()
        if disk:
            with _LOCK:
                _CACHED_MODELS = disk
            return list(disk)
    cfg = runner.load_config()
    if os.environ.get("ORCH_FAKE") == "1":
        models = _preset_models(cfg)
        with _LOCK:
            _CACHED_MODELS = models
        return list(models)
    opencode_bin = shutil.which(cfg.get("opencode_bin", "opencode"))
    if not opencode_bin:
        return list(_CACHED_MODELS)
    try:
        proc = subprocess.run(
            [opencode_bin, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        if proc.returncode == 0:
            models = [line.strip() for line in proc.stdout.splitlines() if "/" in line.strip()]
            if models:
                with _LOCK:
                    _CACHED_MODELS = models
                _save_disk_cache(models)
    except (OSError, subprocess.SubprocessError):
        pass
    return list(_CACHED_MODELS)


def list_models(refresh: bool = False) -> dict:
    """Return active tiers, configured presets, and all discovered models."""
    cfg = runner.load_config()
    presets = cfg.get("model_presets") or {}
    if refresh:
        available = discover_models(refresh=True)
    else:
        available = list(_CACHED_MODELS) or _load_disk_cache()
    if not available:
        available = _preset_models(cfg)
    return {
        "tiers": cfg.get("tiers") or {},
        "tier_sources": tier_sources(),
        "limits": safety.runtime_limits(cfg),
        "presets": {
            "brain": list(presets.get("brain") or presets.get("reasoning") or []),
            "fast": list(presets.get("fast") or []),
            "reasoning": list(presets.get("reasoning") or []),
        },
        "available": available,
    }


_REASON_KW_RE = re.compile(
    r"\b(?:arch|architect|architecture|reason|reasoning|complex|complexity|bug|bugs|security|concurren(?:t|cy)|review|brain|refactor|debug|debugging)\b",
    re.I,
)


def normalize_section_tier(raw: str | None) -> str:
    """Validate optional planner section tier override ('fast' or 'reasoning')."""
    val = str(raw or "").strip().lower()
    return val if val in ("fast", "reasoning") else ""


def resolve_auto_model(
    role: str = "fast",
    task_spec: str = "",
    index: int = 0,
    reasoning_depth: str = "",
    suggested_sections: int = 0,
    section_tier: str = "",
    avoid_providers: set[str] | list[str] | None = None,
    exclude: set[str] | list[str] | None = None,
    approved_paid: set[str] | list[str] | None = None,
) -> str:
    """Pick a healthy model ID automatically honoring validated section tier, cooldowns, and provider spread."""
    cfg = runner.load_config()
    tiers = cfg.get("tiers") or {}
    presets = cfg.get("model_presets") or {}
    fast_list = [m for m in (presets.get("fast") or []) if m]
    reason_list = [m for m in (presets.get("reasoning") or []) if m]
    explicit_tier = normalize_section_tier(section_tier)
    role_l = f"{role} {task_spec}".lower()
    depth_l = str(reasoning_depth or "").lower()
    if explicit_tier == "reasoning":
        wants_reason = True
    elif explicit_tier == "fast":
        wants_reason = False
    else:
        wants_reason = (
            bool(_REASON_KW_RE.search(role_l))
            or depth_l == "high"
            or (int(suggested_sections or 0) >= 3 and depth_l != "low" and index == 0)
        )
    target_tier = "reasoning" if wants_reason else "fast"
    cand = ""
    if wants_reason:
        cand = tiers.get("reasoning") or tiers.get("brain") or (reason_list[0] if reason_list else "")
    if not cand:
        if index > 0 and fast_list:
            excl_frags = auto_exclude_substrings(cfg)
            healthy = [m for m in fast_list if not any(x in m for x in excl_frags)]
            pool = healthy or fast_list
            cand = pool[index % len(pool)]
        else:
            cand = tiers.get("fast") or (fast_list[0] if fast_list else "") or tiers.get("reasoning") or ""

    excl = {str(x).strip() for x in (exclude or []) if str(x).strip()}
    avoid_p = {str(p).strip().lower() for p in (avoid_providers or []) if str(p).strip()}
    paid_ok = {str(p).strip().lower() for p in (approved_paid or []) if str(p).strip()}
    busy_p = failover.active_providers_snapshot()

    cand_blocked_paid = bool(cand and failover.is_paid_model(cand, cfg) and failover.provider_of(cand) not in paid_ok)
    cand_in_cd = bool(cand and failover.cooldown_info(cand)[0])
    cand_prov = failover.provider_of(cand) if cand else ""
    cand_prov_busy = bool(cand_prov and (cand_prov in avoid_p or busy_p.get(cand_prov, 0) > 0))
    if cand and cand not in excl and not cand_blocked_paid and not cand_in_cd and not cand_prov_busy:
        return cand

    # Prefer healthy non-cooldown model avoiding busy/sibling providers and excluded models
    alt, _ = failover.next_healthy_model(
        target_tier,
        exclude=excl,
        prefer_different_provider=True,
        approved_paid=paid_ok,
        cfg=cfg,
        avoid_providers=avoid_p,
    )
    if alt:
        return alt
    return cand


def optimizer_config() -> dict:
    """Return optimizer settings from config.yaml merged with safe defaults."""
    cfg = runner.load_config()
    raw = cfg.get("optimizer") if isinstance(cfg.get("optimizer"), dict) else {}
    raw_m = raw.get("mode")
    mode = "off" if raw_m is False else str(raw_m or "off").strip().lower()
    if mode not in ("off", "auto", "always"):
        mode = "off"
    raw_t = raw.get("timeout_sec")
    default_opt_t = int(((cfg.get("timeouts") or {}).get("optimizer")) or 30)
    return {
        "mode": mode,
        "model": str(raw.get("model") or "auto").strip() or "auto",
        "timeout_sec": max(3, min(120, int(raw_t if raw_t is not None else default_opt_t))),
        "min_chars": max(50, int(raw.get("min_chars", 400))),
        "fidelity_check": bool(raw.get("fidelity_check", True)),
        "max_questions": max(1, min(3, int(raw.get("max_questions", 3)))),
    }


def resolve_optimizer_model(override: str = "") -> str:
    """Resolve cheap fast model for prompt optimizer honoring auto health filtering."""
    cfg = runner.load_config()
    tiers = cfg.get("tiers") or {}
    opt = optimizer_config()
    presets = cfg.get("model_presets") or {}
    fast_list = [m for m in (presets.get("fast") or []) if m]
    excl_frags = auto_exclude_substrings(cfg)
    opt_pool_excl = tuple(dict.fromkeys([*excl_frags, "3.6-flash"]))
    healthy = [m for m in fast_list if not any(x in m for x in opt_pool_excl)]

    ov = (override or "").strip()
    if ov and ov.lower() != "auto":
        return ov
    cfg_m = str(opt.get("model") or "").strip()
    if cfg_m and cfg_m.lower() != "auto":
        return cfg_m
    t_opt = str(tiers.get("optimizer") or "").strip()
    if t_opt and not any(x in t_opt for x in excl_frags):
        return t_opt
    if healthy:
        return healthy[0]
    return str(tiers.get("fast") or tiers.get("brain") or "")


def set_tiers(
    fast: str | None = None,
    reasoning: str | None = None,
    brain: str | None = None,
    optimizer: str | None = None,
) -> dict:
    """Persist updated brain/fast/reasoning/optimizer model IDs into .agent-orch/overrides.yaml without modifying config.yaml."""
    with _LOCK:
        over = runner.load_overrides()
        over_tiers = dict(over.get("tiers") or {})
        if brain is not None and brain.strip():
            over_tiers["brain"] = brain.strip()
        if fast is not None and fast.strip():
            over_tiers["fast"] = fast.strip()
        if reasoning is not None and reasoning.strip():
            over_tiers["reasoning"] = reasoning.strip()
        if optimizer is not None and optimizer.strip():
            over_tiers["optimizer"] = optimizer.strip()
        over["tiers"] = over_tiers
        op = runner.overrides_path()
        op.parent.mkdir(parents=True, exist_ok=True)
        tmp = op.with_suffix(".yaml.tmp")
        tmp.write_text(yaml.safe_dump(over, sort_keys=False), encoding="utf-8")
        safety._atomic_replace(tmp, op)
        cfg = runner.load_config()
        sources = tier_sources(base_cfg=runner.load_base_config(), over_cfg=over)
    return {"tiers": dict(cfg.get("tiers") or {}), "tier_sources": sources, "overrides_path": str(op)}

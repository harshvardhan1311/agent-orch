"""Model catalog discovery, disk caching, Auto selection, and tier persistence."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import yaml

import runner

_LOCK = threading.Lock()
_CACHED_MODELS: list[str] = []
_CACHE_TTL_SEC = 600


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
        "presets": {
            "brain": list(presets.get("brain") or presets.get("reasoning") or []),
            "fast": list(presets.get("fast") or []),
            "reasoning": list(presets.get("reasoning") or []),
        },
        "available": available,
    }


def resolve_auto_model(role: str = "fast", task_spec: str = "", index: int = 0) -> str:
    """Pick a healthy model ID automatically from presets/tiers based on role and task."""
    cfg = runner.load_config()
    tiers = cfg.get("tiers") or {}
    presets = cfg.get("model_presets") or {}
    fast_list = [m for m in (presets.get("fast") or []) if m]
    reason_list = [m for m in (presets.get("reasoning") or []) if m]
    role_l = f"{role} {task_spec}".lower()
    if any(k in role_l for k in ("arch", "reason", "complex", "bug", "security", "concurren", "comp", "review", "brain")):
        cand = tiers.get("reasoning") or tiers.get("brain") or (reason_list[0] if reason_list else "")
        if cand:
            return cand
    if index > 0 and fast_list:
        healthy = [m for m in fast_list if not any(x in m for x in ("-free", "3.8-flash"))]
        pool = healthy or fast_list
        return pool[index % len(pool)]
    return tiers.get("fast") or (fast_list[0] if fast_list else "") or tiers.get("reasoning") or ""


def set_tiers(
    fast: str | None = None,
    reasoning: str | None = None,
    brain: str | None = None,
) -> dict:
    """Persist updated brain/fast/reasoning model IDs into config.yaml."""
    with _LOCK:
        cfg = runner.load_config()
        tiers = dict(cfg.get("tiers") or {})
        if brain is not None and brain.strip():
            tiers["brain"] = brain.strip()
        if fast is not None and fast.strip():
            tiers["fast"] = fast.strip()
        if reasoning is not None and reasoning.strip():
            tiers["reasoning"] = reasoning.strip()
        cfg["tiers"] = tiers
        cfg_path = Path(__file__).resolve().parent / "config.yaml"
        cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    return {"tiers": tiers}

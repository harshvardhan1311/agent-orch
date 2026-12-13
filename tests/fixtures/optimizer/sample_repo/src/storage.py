"""JSON state storage helper for optimizer live eval."""

import json
from pathlib import Path


def save_state(root: Path, rel: str, data: dict) -> Path:
    target = Path(root) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return target

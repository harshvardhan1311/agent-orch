"""Safe workspace filesystem browser, lazy file tree, context loader, and attachment manager."""

import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import string
import subprocess
import threading
import time
import uuid

import yaml

SKIP_DIRS = {
    ".git",
    ".orch",
    ".agent-orch",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "target",
    "__pycache__",
    ".pytest_cache",
}

BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".bmp", ".svgz",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".pyd", ".so", ".dylib", ".pyc", ".pyo",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp3", ".mp4", ".wav", ".ogg", ".avi", ".mov",
    ".bin", ".dat", ".db", ".sqlite", ".sqlite3",
}

EXCLUDED_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.kdbx",
    "id_rsa",
    "id_rsa.*",
    "id_ed25519",
    "id_ed25519.*",
    "id_dsa",
    "id_ecdsa",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
)

MAX_CONTEXT_FILE_BYTES = 131072  # 128 KB per file read
MAX_UPLOAD_BYTES = 524288        # 512 KB per dropped attachment
CONTEXT_TOKEN_BUDGET = 12000     # default ~48 KB text budget


def get_context_token_budget() -> int:
    """Return max_context_tokens from config.yaml, falling back to CONTEXT_TOKEN_BUDGET."""
    cfg_path = Path(__file__).resolve().parent / "config.yaml"
    try:
        if cfg_path.is_file():
            raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            if isinstance(raw, dict) and raw.get("max_context_tokens"):
                return max(500, int(raw["max_context_tokens"]))
    except Exception:
        pass
    return CONTEXT_TOKEN_BUDGET


def is_excluded_secret(rel_or_name: str) -> bool:
    """Return True if filename or any path segment matches a default secret/sensitive pattern."""
    parts = Path(rel_or_name.replace("\\", "/")).parts
    for part in parts:
        low = part.lower()
        for pat in EXCLUDED_PATTERNS:
            if fnmatch.fnmatch(low, pat):
                return True
    return False


def is_binary_file(path: Path) -> bool:
    """Detect binary files by extension or NUL byte sniff."""
    if path.suffix.lower() in BINARY_EXTS:
        return True
    try:
        with path.open("rb") as fh:
            chunk = fh.read(2048)
        return b"\x00" in chunk
    except OSError:
        return True


def _assert_no_symlink_escape(root: Path, candidate: Path) -> None:
    """Ensure candidate and every intermediate symlink component stay inside root."""
    root_res = root.resolve()
    rel = candidate.relative_to(root_res) if candidate.is_absolute() and candidate.is_relative_to(root_res) else None
    if rel is None:
        # Walk raw path segments from root before resolving symlinks
        cur = root_res
        for part in candidate.parts:
            if part in ("", "."):
                continue
            cur = cur / part
            if cur.is_symlink():
                target = cur.resolve()
                if not target.is_relative_to(root_res):
                    raise PermissionError("Symlink escapes project root")
    resolved = (root_res / candidate).resolve() if not candidate.is_absolute() else candidate.resolve()
    if not resolved.is_relative_to(root_res):
        raise PermissionError("Path escapes project root")


def resolve_safe_path(project_root: str | Path, rel_path: str, *, allow_orch_attachments: bool = False) -> Path:
    """Resolve rel_path strictly inside project_root, blocking traversal and symlink escapes."""
    root = Path(project_root).resolve()
    raw = (rel_path or "").replace("\\", "/").strip()
    if not raw or "\x00" in raw:
        raise PermissionError("Empty or invalid relative path")
    p = Path(raw)
    if p.is_absolute() or re.match(r"^[A-Za-z]:", raw):
        raise PermissionError("Absolute paths are not allowed for workspace files")
    if ".." in p.parts:
        raise PermissionError("Path traversal ('..') is not allowed")

    cur = root
    for part in p.parts:
        if part in ("", "."):
            continue
        cur = cur / part
        if cur.is_symlink():
            if not cur.resolve().is_relative_to(root):
                raise PermissionError("Symlink escapes project root")
    resolved = cur.resolve()
    if not resolved.is_relative_to(root):
        raise PermissionError("Path escapes project root")

    norm_rel = resolved.relative_to(root).as_posix()
    if allow_orch_attachments and norm_rel.startswith(".orch"):
        if not norm_rel.startswith(".orch/attachments/"):
            raise PermissionError("Access to internal .orch directory is blocked")
    elif any(seg in SKIP_DIRS or seg.endswith(".egg-info") for seg in Path(norm_rel).parts):
        raise PermissionError("Access to internal or ignored directory is blocked")
    if is_excluded_secret(norm_rel):
        raise PermissionError(f"Sensitive file excluded by security policy: {Path(norm_rel).name}")
    return resolved


def approx_tokens(size_bytes: int) -> int:
    return max(1, (int(size_bytes) + 3) // 4) if size_bytes > 0 else 0


def list_tree(project_root: str | Path, rel_dir: str = "", query: str = "", limit: int = 200) -> dict:
    """Lazy-load directory children (folders first) or search workspace files safely."""
    root = Path(project_root).resolve()
    q = (query or "").strip().lower()
    if q:
        matches: list[dict] = []
        queue: list[Path] = [Path()]
        while queue and len(matches) < limit:
            cur_rel = queue.pop(0)
            cur_abs = (root / cur_rel).resolve()
            if not cur_abs.is_relative_to(root):
                continue
            try:
                entries = sorted((root / cur_rel).iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
            except OSError:
                continue
            for ent in entries:
                if ent.name in SKIP_DIRS or ent.name.endswith(".egg-info"):
                    continue
                if ent.is_symlink() and not ent.resolve().is_relative_to(root):
                    continue
                child_rel = (cur_rel / ent.name).as_posix()
                excluded = is_excluded_secret(child_rel)
                if ent.is_dir():
                    if not excluded:
                        queue.append(cur_rel / ent.name)
                    if q in child_rel.lower():
                        matches.append({
                            "path": child_rel,
                            "name": ent.name,
                            "kind": "dir",
                            "size": 0,
                            "approx_tokens": 0,
                            "excluded": excluded,
                            "binary": False,
                            "has_children": True,
                        })
                elif ent.is_file() and q in child_rel.lower():
                    sz = ent.stat().st_size if ent.exists() else 0
                    bin_flag = excluded is False and is_binary_file(ent)
                    matches.append({
                        "path": child_rel,
                        "name": ent.name,
                        "kind": "file",
                        "size": sz,
                        "approx_tokens": 0 if (excluded or bin_flag) else approx_tokens(min(sz, MAX_CONTEXT_FILE_BYTES)),
                        "excluded": excluded,
                        "binary": bin_flag,
                        "has_children": False,
                    })
                if len(matches) >= limit:
                    break
        return {"cwd": str(root), "rel_dir": rel_dir, "query": query, "items": matches[:limit]}

    base_dir = root if not rel_dir.strip() else resolve_safe_path(root, rel_dir)
    if not base_dir.is_dir():
        raise FileNotFoundError("Directory not found")
    items: list[dict] = []
    try:
        entries = sorted(base_dir.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    except OSError as exc:
        raise PermissionError(f"Cannot list directory: {exc}") from exc

    for ent in entries:
        if ent.name in SKIP_DIRS or ent.name.endswith(".egg-info"):
            continue
        if ent.is_symlink() and not ent.resolve().is_relative_to(root):
            continue
        rel = ent.relative_to(root).as_posix()
        excluded = is_excluded_secret(rel)
        if ent.is_dir():
            items.append({
                "path": rel,
                "name": ent.name,
                "kind": "dir",
                "size": 0,
                "approx_tokens": 0,
                "excluded": excluded,
                "binary": False,
                "has_children": True,
            })
        elif ent.is_file():
            try:
                sz = ent.stat().st_size
            except OSError:
                sz = 0
            bin_flag = False if excluded else is_binary_file(ent)
            items.append({
                "path": rel,
                "name": ent.name,
                "kind": "file",
                "size": sz,
                "approx_tokens": 0 if (excluded or bin_flag) else approx_tokens(min(sz, MAX_CONTEXT_FILE_BYTES)),
                "excluded": excluded,
                "binary": bin_flag,
                "has_children": False,
            })
        if len(items) >= limit:
            break
    return {"cwd": str(root), "rel_dir": base_dir.relative_to(root).as_posix() if base_dir != root else "", "query": "", "items": items}


def inspect_context_item(project_root: str | Path, rel_path: str) -> dict:
    """Validate and describe one attached context file, folder, or .orch attachment."""
    root = Path(project_root).resolve()
    norm = (rel_path or "").replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    allow_att = norm.startswith(".orch/attachments/")
    target = resolve_safe_path(root, norm, allow_orch_attachments=allow_att)
    if not target.exists():
        raise FileNotFoundError(f"Path not found: {norm}")
    rel = target.relative_to(root).as_posix()
    if target.is_dir():
        files_inside = []
        total_sz = 0
        for p in sorted(target.rglob("*")):
            if p.is_file() and not any(part in SKIP_DIRS for part in p.relative_to(root).parts):
                r = p.relative_to(root).as_posix()
                if is_excluded_secret(r) or is_binary_file(p):
                    continue
                sz = min(p.stat().st_size, MAX_CONTEXT_FILE_BYTES)
                total_sz += sz
                files_inside.append(r)
                if len(files_inside) >= 20:
                    break
        return {
            "path": rel,
            "name": target.name or rel,
            "kind": "dir",
            "size": total_sz,
            "approx_tokens": approx_tokens(total_sz),
            "file_count": len(files_inside),
        }
    if is_binary_file(target):
        raise ValueError(f"Binary files cannot be attached as text context: {rel}")
    sz = target.stat().st_size
    if sz > MAX_UPLOAD_BYTES:
        raise ValueError(f"File exceeds size cap ({MAX_UPLOAD_BYTES} bytes): {rel}")
    return {
        "path": rel,
        "name": target.name,
        "kind": "attachment" if allow_att else "file",
        "size": sz,
        "approx_tokens": approx_tokens(min(sz, MAX_CONTEXT_FILE_BYTES)),
    }


def read_context_snippets(
    project_root: str | Path,
    context_items: list[dict],
    redact_fn=None,
    budget_tokens: int | None = None,
) -> tuple[str, dict]:
    """Read attached context files up to token budget and return (prompt_block, stats)."""
    root = Path(project_root).resolve()
    chunks: list[str] = []
    total_size = 0
    total_tokens = 0
    used_chars = 0
    eff_budget = max(500, int(budget_tokens)) if budget_tokens is not None else get_context_token_budget()
    char_budget = eff_budget * 4

    for item in context_items or []:
        rel = str(item.get("path") or "").strip()
        if not rel:
            continue
        try:
            allow_att = rel.startswith(".orch/attachments/")
            fp = resolve_safe_path(root, rel, allow_orch_attachments=allow_att)
        except Exception:
            continue
        if fp.is_dir():
            sub_files = []
            for p in sorted(fp.rglob("*")):
                if p.is_file() and not any(part in SKIP_DIRS for part in p.relative_to(root).parts):
                    sr = p.relative_to(root).as_posix()
                    if not is_excluded_secret(sr) and not is_binary_file(p):
                        sub_files.append(sr)
                    if len(sub_files) >= 15:
                        break
            snippet = f"Folder {rel}: " + (", ".join(sub_files) or "(empty)")
            total_size += int(item.get("size") or 0)
            total_tokens += int(item.get("approx_tokens") or approx_tokens(len(snippet)))
            if used_chars < char_budget:
                chunks.append(snippet[: char_budget - used_chars])
                used_chars += len(chunks[-1])
        elif fp.is_file() and not is_binary_file(fp):
            sz = fp.stat().st_size
            total_size += sz
            tok = approx_tokens(min(sz, MAX_CONTEXT_FILE_BYTES))
            total_tokens += tok
            if used_chars < char_budget:
                try:
                    raw = fp.read_text(encoding="utf-8", errors="replace")[: min(MAX_CONTEXT_FILE_BYTES, char_budget - used_chars)]
                except OSError:
                    continue
                if redact_fn:
                    raw = redact_fn(raw)
                chunks.append(f"--- {rel} ---\n{raw}")
                used_chars += len(chunks[-1])

    stats = {
        "count": len(context_items or []),
        "total_size": total_size,
        "total_tokens": total_tokens,
        "budget_tokens": eff_budget,
        "over_budget": total_tokens > eff_budget,
    }
    return "\n\n".join(chunks), stats


def save_attachment(project_root: str | Path, session_id: str, filename: str, data: bytes) -> dict:
    """Save a drag-and-dropped file strictly inside .orch/attachments/<session>/ with size & secret checks."""
    root = Path(project_root).resolve()
    raw_name = Path(filename or "attachment.txt").name
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", raw_name).strip(".") or f"file_{uuid.uuid4().hex[:6]}.txt"
    if is_excluded_secret(safe_name) or is_excluded_secret(raw_name):
        raise PermissionError(f"Cannot attach sensitive file: {raw_name}")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ValueError(f"Attachment exceeds {MAX_UPLOAD_BYTES} byte cap")
    if b"\x00" in data[:2048]:
        raise ValueError("Binary attachments are not supported in text context")

    safe_sess = re.sub(r"[^A-Za-z0-9_-]", "", session_id or "default") or "default"
    att_dir = (root / ".orch" / "attachments" / safe_sess).resolve()
    if not att_dir.is_relative_to(root):
        raise PermissionError("Attachment path escaped project root")
    att_dir.mkdir(parents=True, exist_ok=True)
    dest = (att_dir / safe_name).resolve()
    if not dest.is_relative_to(att_dir):
        raise PermissionError("Attachment filename escaped attachments directory")
    dest.write_bytes(data)
    rel = dest.relative_to(root).as_posix()
    return {
        "path": rel,
        "name": safe_name,
        "kind": "attachment",
        "size": len(data),
        "approx_tokens": approx_tokens(len(data)),
    }


def _windows_drives() -> list[str]:
    if os.name != "nt":
        return ["/"]
    if hasattr(os, "listdrives"):
        return list(os.listdrives())
    drives = []
    for ch in string.ascii_uppercase:
        d = f"{ch}:\\"
        if os.path.exists(d):
            drives.append(d)
    return drives


def validate_directory(path_str: str) -> dict:
    """Validate path existence, directory status, readability, and git status."""
    raw = (path_str or "").strip()
    if not raw:
        return {"path": "", "exists": False, "is_dir": False, "readable": False, "is_git_repo": False, "error": "Path is empty"}
    if os.name == "nt" and re.match(r"^[A-Za-z]:$", raw):
        raw += "\\"
    p = Path(raw).expanduser()
    try:
        resolved = p.resolve()
    except OSError as exc:
        return {"path": raw, "exists": False, "is_dir": False, "readable": False, "is_git_repo": False, "error": str(exc)}
    if not resolved.exists():
        return {"path": str(resolved), "exists": False, "is_dir": False, "readable": False, "is_git_repo": False, "error": "Path does not exist"}
    if not resolved.is_dir():
        return {"path": str(resolved), "exists": True, "is_dir": False, "readable": False, "is_git_repo": False, "error": "Path is not a directory"}
    try:
        list(resolved.iterdir())
        readable = True
    except OSError:
        readable = False
    is_git = False
    if readable:
        if (resolved / ".git").exists():
            is_git = True
        else:
            import sandbox
            is_git = sandbox.git_repo_root(resolved) is not None
    try:
        is_home = resolved == Path.home().resolve()
    except (OSError, RuntimeError):
        is_home = False
    return {
        "path": str(resolved),
        "name": resolved.name or str(resolved),
        "exists": True,
        "is_dir": True,
        "readable": readable,
        "is_git_repo": is_git,
        "is_home": is_home,
        "error": "" if readable else "Directory is not readable",
    }


def browse_directory(path_str: str | None = None) -> dict:
    """Return breadcrumbs, drives, validation info, and child folders (folders-only) for path_str."""
    target = (path_str or "").strip() or str(Path.home())
    info = validate_directory(target)
    resolved = Path(info["path"] or target)
    breadcrumbs: list[dict] = []
    if info["exists"] and info["is_dir"]:
        parts = resolved.parts
        cur = Path(parts[0])
        breadcrumbs.append({"name": parts[0], "path": str(cur)})
        for part in parts[1:]:
            cur = cur / part
            breadcrumbs.append({"name": part, "path": str(cur)})

    folders: list[dict] = []
    if info["exists"] and info["is_dir"] and info["readable"]:
        try:
            subs = sorted((p for p in resolved.iterdir() if p.is_dir() and not p.name.startswith(".")), key=lambda x: x.name.lower())
            for sub in subs[:120]:
                folders.append({
                    "name": sub.name,
                    "path": str(sub),
                    "is_git_repo": (sub / ".git").exists(),
                })
        except OSError:
            pass

    parent = str(resolved.parent) if info["exists"] and resolved.parent != resolved else ""
    return {
        **info,
        "parent": parent,
        "breadcrumbs": breadcrumbs,
        "drives": _windows_drives(),
        "folders": folders,
    }


def init_git_repo(path_str: str) -> dict:
    """Explicitly run `git init` inside an already validated directory."""
    info = validate_directory(path_str)
    if not info["exists"] or not info["is_dir"] or not info["readable"]:
        raise ValueError(info.get("error") or "Invalid directory")
    if info["is_git_repo"]:
        return info
    git_bin = shutil.which("git")
    if not git_bin:
        raise RuntimeError("git binary not found on PATH")
    res = subprocess.run([git_bin, "init"], cwd=info["path"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "git init failed")
    return validate_directory(info["path"])


def _recent_file(app_root: Path) -> Path:
    return app_root.resolve() / ".agent-orch" / "recent_projects.json"


def load_recent_projects(app_root: Path) -> list[dict]:
    fp = _recent_file(app_root)
    items: list[dict] = []
    if fp.is_file():
        try:
            raw = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                for p in raw:
                    if isinstance(p, str) and Path(p).is_dir():
                        info = validate_directory(p)
                        items.append({"name": info.get("name") or Path(p).name, "path": info["path"], "is_git_repo": info["is_git_repo"]})
        except (OSError, ValueError):
            pass
    return items


def save_recent_projects(app_root: Path, paths: list[str]) -> list[dict]:
    fp = _recent_file(app_root)
    fp.parent.mkdir(parents=True, exist_ok=True)
    dedup: list[str] = []
    for p in paths:
        rp = str(Path(p).resolve())
        if rp not in dedup and Path(rp).is_dir():
            dedup.append(rp)
    fp.write_text(json.dumps(dedup[:20], indent=2), encoding="utf-8")
    return load_recent_projects(app_root)


def add_recent_project(app_root: Path, path_str: str) -> list[dict]:
    info = validate_directory(path_str)
    if not info["exists"] or not info["is_dir"] or not info["readable"]:
        raise ValueError(info.get("error") or "Directory is invalid")
    existing = [item["path"] for item in load_recent_projects(app_root)]
    return save_recent_projects(app_root, [info["path"]] + [p for p in existing if p != info["path"]])


def remove_recent_project(app_root: Path, path_str: str) -> list[dict]:
    """Remove path_str from the recent project list ONLY (never deletes files on disk)."""
    target = str(Path(path_str).resolve())
    existing = [item["path"] for item in load_recent_projects(app_root) if item["path"] != target]
    return save_recent_projects(app_root, existing)


OPENCODE_INJECT_MARKER = "?:\\**"
_INJECT_LEDGER_LOCK = threading.Lock()


def parse_jsonc_dict(raw: bytes | str | None) -> dict | None:
    """Parse JSON or JSONC (line/block comments and trailing commas) into a dict, returning None if invalid."""
    if not raw:
        return None
    txt = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
    stripped = re.sub(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/', lambda m: m.group(0) if m.group(0).startswith('"') else "", txt)
    stripped = re.sub(r",(\s*[}\]])", r"\1", stripped)
    try:
        obj = json.loads(stripped)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def is_opencode_injected_content(raw: bytes | str | None) -> bool:
    """True when text/bytes carry agent-orch's injected restricted_opencode_permissions rules."""
    obj = parse_jsonc_dict(raw)
    if not obj:
        return False
    perms = obj.get("permissions")
    if not isinstance(perms, list):
        return False
    has_ext = any(isinstance(r, dict) and r.get("action") == "read" and r.get("resource") == OPENCODE_INJECT_MARKER and r.get("effect") == "deny" for r in perms)
    has_browser = any(isinstance(r, dict) and r.get("action") == "browser" and r.get("resource") == "*" and r.get("effect") == "deny" for r in perms)
    return bool(has_ext and has_browser)


def build_injected_opencode_jsonc(orig_bytes: bytes | None, policy_obj: dict) -> str:
    """Merge pre-existing .opencode/opencode.jsonc user config with agent-orch security overrides (valid JSON)."""
    merged = dict(parse_jsonc_dict(orig_bytes) or {})
    if merged:
        merged.setdefault("$schema", policy_obj.get("$schema", "https://opencode.ai/config.json"))
        existing_p = merged.get("permissions")
        base_rules = list(existing_p) if isinstance(existing_p, list) else []
        merged["permissions"] = base_rules + list(policy_obj["permissions"])
    else:
        merged = policy_obj
    return json.dumps(merged, indent=2) + "\n"


def inject_ledger_path(root: str | Path) -> Path:
    return Path(root).resolve() / ".agent-orch" / "opencode_injections.json"


def update_inject_ledger(ledger_path: Path, updater) -> dict:
    """Atomically read, mutate, and persist the crash-recovery OpenCode injection ledger."""
    with _INJECT_LEDGER_LOCK:
        data: dict = {}
        if ledger_path.is_file():
            try:
                loaded = json.loads(ledger_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        res = updater(data)
        if data:
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = ledger_path.with_suffix(f".{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            for attempt in range(4):
                try:
                    tmp.replace(ledger_path)
                    break
                except PermissionError:
                    if attempt >= 3:
                        tmp.unlink(missing_ok=True)
                        raise
                    time.sleep(0.03 * (attempt + 1))
        elif ledger_path.exists():
            try:
                ledger_path.unlink()
            except OSError:
                pass
        return res if isinstance(res, dict) else data

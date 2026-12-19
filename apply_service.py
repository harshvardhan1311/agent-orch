"""Apply service: conflict/dirty-target detection, backup writing, line-ending preservation, and confirmed apply."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Callable
import uuid

import fs_utils
import safety
import sandbox


class ApplyBlockedError(ValueError):
    """Structured error raised when apply_output requires verification override or per-file overwrite."""

    def __init__(self, code: str, message: str, detail: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail or {}


def preserve_line_endings(content: str, ref_bytes: bytes | None) -> bytes:
    """Encode content preserving CRLF if ref_bytes used CRLF exclusively, otherwise LF."""
    raw = content.encode("utf-8")
    if ref_bytes is None:
        return raw
    has_crlf = b"\r\n" in ref_bytes
    without_crlf = ref_bytes.replace(b"\r\n", b"")
    has_lf_only = b"\n" in without_crlf
    if has_crlf and not has_lf_only:
        return raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return raw.replace(b"\r\n", b"\n")


def detect_apply_conflicts(
    cwd: Path,
    staged: list[dict],
    *,
    base_commit: str = "",
    repo_root: Path | None = None,
    base_manifest: dict[str, bytes] | None = None,
    base_hashes: dict[str, str | None] | None = None,
) -> list[dict]:
    """Identify staged targets whose working-tree contents changed since the run baseline snapshot."""
    root = cwd.resolve()
    has_baseline = bool((repo_root and base_commit) or (base_manifest is not None and len(base_manifest) > 0) or (base_hashes is not None and len(base_hashes) > 0))
    conflicts: list[dict] = []
    for item in staged:
        if _is_injected_opencode_target(item, root):
            continue
        rel = Path(str(item.get("path") or "")).as_posix().lstrip("/")
        if not rel or rel.startswith("..") or _is_injected_opencode_target(item, root):
            continue
        dest = (root / rel).resolve()
        if not dest.is_relative_to(root):
            continue
        disk_exists = dest.is_file()
        disk_bytes = dest.read_bytes() if disk_exists else b""
        disk_hash = hashlib.sha256(disk_bytes).hexdigest() if disk_exists else None

        if base_hashes:
            b_hash = base_hashes.get(rel)
            changed = disk_hash != b_hash
        elif repo_root and base_commit:
            rel_sub = root.relative_to(repo_root) if root != repo_root and root.is_relative_to(repo_root) else Path()
            git_rel = (rel_sub / rel).as_posix() if str(rel_sub) != "." else rel
            b_exists, b_bytes = sandbox.git_blob_bytes(repo_root, base_commit, git_rel)
            if os.name == "nt":
                changed = (disk_exists != b_exists) or (disk_bytes.replace(b"\r\n", b"\n") != b_bytes.replace(b"\r\n", b"\n"))
            else:
                changed = (disk_exists != b_exists) or (disk_bytes != b_bytes)
        elif base_manifest is not None:
            b_exists = rel in base_manifest
            b_bytes = base_manifest.get(rel, b"")
            changed = (disk_exists != b_exists) or (disk_bytes != b_bytes)
        else:
            # No run snapshot recorded; only flag if destination already exists on disk
            changed = disk_exists and not has_baseline

        if changed:
            conflicts.append({
                "path": rel,
                "disk_exists": disk_exists,
                "reason": "Modified in working tree since run snapshot" if disk_exists else "Deleted in working tree since run snapshot",
            })
    return conflicts


def _is_injected_opencode_target(item: dict, cwd: Path | None = None) -> bool:
    rel = Path(str(item.get("path") or "")).as_posix().lstrip("/")
    if rel != ".opencode/opencode.jsonc":
        return False
    if fs_utils.is_opencode_injected_content(str(item.get("content") or "")):
        return True
    src = item.get("src_path")
    if src and safety.is_opencode_injected_path(str(src)):
        return True
    return bool(cwd and safety.is_opencode_injected_path(cwd / rel))


def apply_files(
    cwd: Path,
    staged: list[dict],
    *,
    backup_dir: Path | None = None,
    overwrite_files: set[str] | list[str] | None = None,
    base_commit: str = "",
    repo_root: Path | None = None,
    base_manifest: dict[str, bytes] | None = None,
    base_hashes: dict[str, str | None] | None = None,
) -> list[str]:
    """Write confirmed staged file contents into cwd, backing up originals and preserving line endings."""
    root = cwd.resolve()
    applied: list[str] = []
    _allowed_overwrites = {Path(str(x)).as_posix().lstrip("/") for x in (overwrite_files or [])}
    for item in staged:
        rel = Path(str(item.get("path") or "")).as_posix().lstrip("/")
        if not rel or rel.startswith("..") or _is_injected_opencode_target(item, root):
            continue
        dest = (root / rel).resolve()
        if not dest.is_relative_to(root):
            continue

        existing_bytes: bytes | None = None
        if dest.is_file():
            existing_bytes = dest.read_bytes()
            if backup_dir is not None:
                bak = (backup_dir / rel).resolve()
                if bak.is_relative_to(backup_dir.resolve()):
                    bak.parent.mkdir(parents=True, exist_ok=True)
                    bak.write_bytes(existing_bytes)

        if item.get("deleted"):
            if dest.is_file():
                dest.unlink()
            applied.append(rel)
            continue

        ref_bytes = existing_bytes
        if ref_bytes is None and repo_root and base_commit:
            rel_sub = root.relative_to(repo_root) if root != repo_root and root.is_relative_to(repo_root) else Path()
            git_rel = (rel_sub / rel).as_posix() if str(rel_sub) != "." else rel
            ok_b, b_data = sandbox.git_blob_bytes(repo_root, base_commit, git_rel)
            if ok_b:
                ref_bytes = b_data
        elif ref_bytes is None and base_manifest and rel in base_manifest:
            ref_bytes = base_manifest[rel]

        dest.parent.mkdir(parents=True, exist_ok=True)
        src_path_raw = item.get("src_path")
        if src_path_raw and Path(str(src_path_raw)).is_file():
            raw_b = Path(str(src_path_raw)).read_bytes()
            try:
                out_bytes = preserve_line_endings(raw_b.decode("utf-8"), ref_bytes)
            except UnicodeDecodeError:
                out_bytes = raw_b
        else:
            out_bytes = preserve_line_endings(str(item.get("content") or ""), ref_bytes)
        dest.write_bytes(out_bytes)
        applied.append(rel)
    return applied


def resolve_staged(
    cwd: Path,
    state: dict,
    load_race_staged_fn: Callable[[str | Path, str, str], tuple[list[dict], str]],
    collect_staged_files_fn: Callable[[Path, list[str]], list[dict]],
) -> list[dict]:
    """Resolve staged apply candidates for Split or persisted/fallback Race runs."""
    comp = state.get("comp_result") or {}
    if comp.get("staged_error"):
        raise ValueError(str(comp["staged_error"]))
    staged = [s for s in (comp.get("staged_files") or []) if not _is_injected_opencode_target(s)]
    if state.get("comp_mode") == "race":
        winner_id = comp.get("winner_id")
        if winner_id:
            persisted, p_err = load_race_staged_fn(cwd, state.get("run_id") or "", winner_id)
            if p_err:
                raise ValueError(p_err)
            if persisted:
                return [s for s in persisted if not _is_injected_opencode_target(s, cwd)]
        cand = next((c for c in comp.get("candidates") or [] if c["agent_id"] == winner_id), None)
        if not cand:
            raise ValueError("No winning Race candidate selected")
        if not staged and cand.get("race_workdir") and Path(cand["race_workdir"]).is_dir():
            staged = collect_staged_files_fn(Path(cand["race_workdir"]), cand.get("files") or [])
    return [s for s in staged if not _is_injected_opencode_target(s, cwd)]


def build_apply_preview(
    cwd: Path,
    state: dict,
    staged: list[dict],
    *,
    base_commit: str = "",
    repo_root: Path | None = None,
    base_manifest: dict[str, bytes] | None = None,
    base_hashes: dict[str, str | None] | None = None,
) -> dict:
    """Compute verification status and dirty working-tree targets for apply confirmation modal."""
    comp = state.get("comp_result") or {}
    overall = comp.get("overall") or "Idle"
    verify_failed = bool(comp) and (overall != "PASS" or (comp.get("mode") == "split" and comp.get("integrated_verify_passed") is False))
    dirty = detect_apply_conflicts(
        cwd,
        staged,
        base_commit=base_commit,
        repo_root=repo_root,
        base_manifest=base_manifest,
        base_hashes=base_hashes,
    ) if staged else []
    return {
        "overall": overall,
        "verify_failed": verify_failed,
        "modified_files": dirty,
        "apply_files": [s.get("path") for s in staged if s.get("path")],
        "run_id": state.get("run_id") or "",
    }


def apply_output(
    cwd: Path,
    state: dict,
    staged: list[dict],
    *,
    confirmed: bool,
    force_failed: bool = False,
    overwrite_files: list[str] | None = None,
    base_commit: str = "",
    repo_root: Path | None = None,
    base_manifest: dict[str, bytes] | None = None,
    base_hashes: dict[str, str | None] | None = None,
) -> tuple[list[str], str]:
    """Validate gates/dirty-targets, back up overwritten files, and write staged changes into cwd."""
    if not confirmed:
        raise ValueError("Confirmation required before applying changes to workspace")
    comp = state.get("comp_result") or {}
    unresolved = [c for c in (comp.get("conflicts") or []) if c.get("resolution") is None]
    if unresolved:
        raise ValueError("Resolve all merge conflicts before applying changes")
    if not staged:
        raise ValueError("No verified integrated changes available to apply")

    overall = comp.get("overall") or "FAIL"
    verify_failed = (overall != "PASS") or (comp.get("mode") == "split" and comp.get("integrated_verify_passed") is False)
    dirty = detect_apply_conflicts(
        cwd,
        staged,
        base_commit=base_commit,
        repo_root=repo_root,
        base_manifest=base_manifest,
        base_hashes=base_hashes,
    )

    if verify_failed and not force_failed:
        raise ApplyBlockedError(
            "verify_failed",
            f"Cannot apply while status is {overall}; tick 'Apply anyway (verification failed)' to override.",
            {"verify_failed": True, "overall": overall, "modified_files": dirty},
        )

    overwrite_set = {Path(str(p)).as_posix().lstrip("/") for p in (overwrite_files or [])}
    unacked = [d for d in dirty if d["path"] not in overwrite_set]
    if unacked:
        names = ", ".join(d["path"] for d in unacked[:4])
        raise ApplyBlockedError(
            "dirty_targets",
            f"Working tree file(s) changed since snapshot ({names}); confirm per-file Overwrite.",
            {"verify_failed": verify_failed, "overall": overall, "modified_files": unacked},
        )

    run_id = state.get("run_id") or uuid.uuid4().hex[:8]
    bak_dir = cwd / ".orch" / "backup" / run_id
    applied = apply_files(
        cwd,
        staged,
        backup_dir=bak_dir,
        overwrite_files=overwrite_set,
        base_commit=base_commit,
        repo_root=repo_root,
        base_manifest=base_manifest,
        base_hashes=base_hashes,
    )
    bak_rel = f".orch/backup/{run_id}" if bak_dir.is_dir() else ""
    applied_runs = list(state.get("applied_runs") or [])
    if run_id and run_id not in applied_runs:
        applied_runs.append(run_id)
    state["applied_runs"] = applied_runs[-50:]
    state["output"]["applied"] = True
    state["output"]["backup_dir"] = bak_rel
    return applied, bak_rel


def sync_comp_output_state(
    state: dict,
    comp: dict,
    comp_report: dict,
    include_verify_log: bool = True,
) -> None:
    """Synchronize comp_result, comp_report, and staged/output fields onto session state in place."""
    state["comp_result"] = comp
    state["comp_report"] = comp_report
    state["output"]["verdict"] = comp["summary"]
    state["output"]["diff"] = comp.get("diff") or ""
    if include_verify_log:
        state["output"]["verify_log"] = comp.get("verify_log") or ""
    staged = [s for s in (comp.get("staged_files") or []) if not _is_injected_opencode_target(s)]
    staged_unverified = bool(comp.get("staged_unverified", False))
    state["output"]["staged_unverified"] = staged_unverified
    state["output"]["staged_files"] = [
        {
            "path": s["path"],
            "size": s.get("size", 0),
            "deleted": s.get("deleted", False),
            "verified": bool(s.get("verified", not staged_unverified if include_verify_log else True)),
        }
        for s in staged
    ]
    state["output"]["apply_files"] = [s["path"] for s in staged]
    state["output"]["applied"] = False


def resolve_apply_base(
    cwd: Path,
    state: dict,
    run_base_commit: str,
    run_repo_root: Path | None,
    run_base_manifest: dict | None,
    snapshot_fn: Callable,
) -> tuple[str, Path | None, dict | None, dict | None]:
    """Resolve base commit, repo root, manifest snapshot, and baseline hashes for apply/preview."""
    base_c = run_base_commit or state.get("run_base_commit") or ""
    repo_r = run_repo_root or (sandbox.git_repo_root(cwd) if base_c else None)
    b_manifest = snapshot_fn(run_base_manifest) if (not base_c and run_base_manifest) else None
    b_hashes = state.get("run_base_hashes") or None
    return base_c, repo_r, b_manifest, b_hashes


def save_output_markdown(cwd: Path, state: dict, redact_fn: Callable[[str], str]) -> dict:
    """Persist redacted final/verdict markdown output under .agent-orch/outputs and return path."""
    text = redact_fn(state["output"].get("final_text") or state["output"].get("verdict") or "No output yet.")
    out_dir = cwd / ".agent-orch" / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    fp = out_dir / f"output-{state['run_id']}.md"
    fp.write_text(text, encoding="utf-8")
    return {"path": str(fp)}

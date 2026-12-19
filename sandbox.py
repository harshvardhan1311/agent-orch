"""Unified workspace isolation Sandbox for Split and Race modes (git worktrees + copy fallback)."""

import difflib
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid

_GIT_LOCK_GUARD = threading.Lock()
_GIT_LOCKS: dict[Path, threading.RLock] = {}


def _repo_lock(repo_root: Path) -> threading.RLock:
    key = repo_root.resolve()
    with _GIT_LOCK_GUARD:
        lk = _GIT_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _GIT_LOCKS[key] = lk
        return lk

import redact
import runner
import safety

_LOG = logging.getLogger("agent_orch.sandbox")

MAX_MANIFEST_FILE_BYTES = 524288  # 512 KB cap per file for manifest snapshot/diff
BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".bmp", ".svgz",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".pyd", ".so", ".dylib", ".pyc", ".pyo",
    ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp3", ".mp4", ".wav", ".ogg", ".avi", ".mov",
    ".bin", ".dat", ".db", ".sqlite", ".sqlite3",
}
SKIP_COPY = {".git", ".orch", ".agent-orch", ".venv", "__pycache__", "node_modules", ".pytest_cache", "dist", "agent_orch.egg-info"}
_EXCLUDE_PATHSPECS = [
    ":(exclude).orch",
    ":(exclude).agent-orch",
    ":(exclude).venv",
    ":(exclude)dist",
    ":(exclude,glob)**/__pycache__/**",
    ":(exclude,glob)**/*.pyc",
    ":(exclude,glob)**/*.pyo",
    ":(exclude,glob)**/node_modules/**",
    ":(exclude,glob)**/.pytest_cache/**",
    ":(exclude,glob)**/*.egg-info/**",
]


def _add_excludes(root: Path) -> list[str]:
    excl = list(_EXCLUDE_PATHSPECS)
    if safety.is_opencode_injected_path(root / ".opencode" / "opencode.jsonc"):
        excl.append(":(exclude).opencode/opencode.jsonc")
    return excl


def _rmtree_win(path: Path) -> None:
    """Remove a directory tree safely on Windows even when git object files are read-only."""
    if not path.exists():
        return

    def _on_err(func, target, _exc):
        try:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
            func(target)
        except OSError:
            pass

    for attempt in range(8):
        try:
            shutil.rmtree(path, onexc=_on_err)
        except TypeError:
            try:
                shutil.rmtree(path, onerror=_on_err)
            except OSError:
                pass
        except OSError:
            pass
        if not path.exists():
            return
        time.sleep(0.08 * (attempt + 1))


def _git(git_bin: str, args: list[str], cwd: Path, env: dict | None = None) -> subprocess.CompletedProcess:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        [git_bin, "-c", "core.longpaths=true", *args],
        cwd=cwd,
        env=merged_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _safe_home_dir() -> Path | None:
    try:
        return Path.home().resolve()
    except (OSError, RuntimeError):
        return None


def home_git_warning(home: Path | None = None) -> str:
    """Return a clear one-line warning (manual rename, never delete) if home folder is a git repo."""
    home_dir = home.resolve() if home is not None else _safe_home_dir()
    if home_dir is None:
        return ""
    git_dir = home_dir / ".git"
    if not git_dir.exists():
        return ""
    if os.name == "nt":
        fix_cmd = f'ren "{git_dir}" .git.backup'
    else:
        fix_cmd = f'mv "{git_dir}" "{home_dir / ".git.backup"}"'
    return redact.redact_secrets(
        f"Home directory {home_dir} contains a .git folder; child projects without their own .git will use manifest receipts instead. "
        f"One-line manual fix (rename, do NOT delete): {fix_cmd}"
    )


def warn_if_home_git_repo(logger: logging.Logger | None = None) -> str:
    """Log startup warning if Path.home()/.git exists; never modifies or deletes it."""
    msg = home_git_warning()
    if msg:
        (logger or _LOG).warning("%s", msg)
    return msg


def git_repo_root(cwd: str | Path) -> Path | None:
    """Return the resolved git repository root if cwd belongs to a project git repo, else None.

    Rejects cwd == Path.home() as well as accidental ancestor .git directories on the user's
    home directory or temp root when cwd is a nested project directory.
    """
    p = Path(cwd).resolve()
    if not p.is_dir():
        return None
    home = _safe_home_dir()
    if home is not None and p == home:
        return None
    if (p / ".git").exists():
        return p
    git_bin = shutil.which("git")
    if not git_bin:
        return None
    res = _git(git_bin, ["rev-parse", "--show-toplevel"], p)
    top = res.stdout.strip()
    if res.returncode != 0 or not top:
        return None
    top_path = Path(top).resolve()
    if top_path != p:
        tmp_root = Path(tempfile.gettempdir()).resolve()
        if (home is not None and top_path == home) or tmp_root.is_relative_to(top_path):
            return None
    return top_path


def _has_head(git_bin: str, repo_root: Path) -> bool:
    res = _git(git_bin, ["rev-parse", "--verify", "HEAD"], repo_root)
    return res.returncode == 0


def snapshot_dirty_tree(cwd: str | Path, run_id: str) -> tuple[str, Path] | None:
    """Snapshot the current workspace (HEAD + staged + unstaged + untracked non-ignored files)
    using a temporary GIT_INDEX_FILE without touching the user's .git/index, HEAD, or working tree.

    Returns (base_commit_sha, repo_root) for git repos, or None for non-git workspaces.
    """
    repo_root = git_repo_root(cwd)
    git_bin = shutil.which("git")
    if not repo_root or not git_bin:
        return None

    tmp_dir = repo_root / ".orch" / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    idx_file = tmp_dir / f"snap_{run_id}_{uuid.uuid4().hex[:6]}.idx"
    if idx_file.exists():
        idx_file.unlink()
    env = {"GIT_INDEX_FILE": str(idx_file)}
    with _repo_lock(repo_root):
        try:
            has_head = _has_head(git_bin, repo_root)
            if has_head:
                _git(git_bin, ["read-tree", "HEAD"], repo_root, env=env)
            add_res = _git(git_bin, ["add", "-A", "--", ".", *_add_excludes(repo_root)], repo_root, env=env)
            if add_res.returncode != 0:
                _git(git_bin, ["add", "-A"], repo_root, env=env)
            tree_res = _git(git_bin, ["write-tree"], repo_root, env=env)
            tree_sha = tree_res.stdout.strip()
            if tree_res.returncode != 0 or not tree_sha:
                raise RuntimeError(f"git write-tree failed: {tree_res.stderr.strip()}")
            commit_args = ["commit-tree", tree_sha]
            if has_head:
                commit_args.extend(["-p", "HEAD"])
            commit_args.extend(["-m", f"orch-snapshot-{run_id}"])
            commit_res = _git(git_bin, commit_args, repo_root)
            commit_sha = commit_res.stdout.strip()
            if commit_res.returncode != 0 or not commit_sha:
                raise RuntimeError(f"git commit-tree failed: {commit_res.stderr.strip()}")
            return commit_sha, repo_root
        finally:
            try:
                if idx_file.exists():
                    idx_file.unlink()
                if tmp_dir.is_dir() and not any(tmp_dir.iterdir()):
                    tmp_dir.rmdir()
            except OSError:
                pass


def _is_binary_path(fp: Path) -> bool:
    if fp.suffix.lower() in BINARY_EXTS:
        return True
    try:
        with fp.open("rb") as fh:
            chunk = fh.read(2048)
        return b"\x00" in chunk
    except OSError:
        return True


def capture_manifest(root_dir: str | Path, *, max_bytes: int = MAX_MANIFEST_FILE_BYTES) -> dict[str, dict]:
    """Capture a safe file manifest {rel_posix: metadata + bounded text bytes}, honoring skip dirs and binary/size caps."""
    out: dict[str, dict] = {}
    root_res = Path(root_dir).resolve()
    if not root_res.is_dir():
        return out
    for root, dirs, files in os.walk(root_res):
        cur_path = Path(root)
        try:
            rel_dir = cur_path.relative_to(root_res)
        except ValueError:
            dirs[:] = []
            continue
        safe_dirs: list[str] = []
        for d in sorted(dirs, key=str.lower):
            if d in SKIP_COPY or d.endswith(".egg-info"):
                continue
            dp = cur_path / d
            try:
                if dp.is_symlink() and not dp.resolve().is_relative_to(root_res):
                    continue
            except OSError:
                continue
            safe_dirs.append(d)
        dirs[:] = safe_dirs
        for fn in sorted(files, key=str.lower):
            if fn.endswith(".pyc"):
                continue
            fp = cur_path / fn
            if fn == "opencode.jsonc" and rel_dir.as_posix() == ".opencode" and safety.is_opencode_injected_path(fp):
                continue
            try:
                if fp.is_symlink() and not fp.resolve().is_relative_to(root_res):
                    continue
                st = fp.stat()
            except OSError:
                continue
            rel = (rel_dir / fn).as_posix() if str(rel_dir) != "." else fn
            sz = int(st.st_size)
            mtime_ns = int(st.st_mtime_ns)
            too_large = sz > max_bytes
            binary = _is_binary_path(fp) if not too_large else (fp.suffix.lower() in BINARY_EXTS)
            if too_large or binary:
                out[rel] = {
                    "size": sz,
                    "mtime_ns": mtime_ns,
                    "sha256": None,
                    "binary": bool(binary),
                    "too_large": bool(too_large),
                    "bytes": None,
                }
                continue
            try:
                raw_b = fp.read_bytes()
            except OSError:
                continue
            out[rel] = {
                "size": len(raw_b),
                "mtime_ns": mtime_ns,
                "sha256": hashlib.sha256(raw_b).hexdigest(),
                "binary": False,
                "too_large": False,
                "bytes": raw_b,
            }
    return out


def diff_manifests(
    before: dict[str, dict],
    after: dict[str, dict],
    *,
    target_files: list[str] | None = None,
    max_diff: int = 5000,
    max_bytes: int = MAX_MANIFEST_FILE_BYTES,
    is_path_allowed=None,
) -> dict:
    """Compare two capture_manifest snapshots into a worker receipt / sandbox finalize dictionary."""
    allowed = {Path(p).as_posix() for p in (target_files or []) if p}
    allow_fn = is_path_allowed or runner._is_path_allowed
    all_paths = sorted(set((before or {}).keys()) | set((after or {}).keys()))

    created: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []
    files_changed: list[str] = []
    skipped_files: list[str] = []
    notes: list[str] = []
    stat_lines: list[str] = []
    diff_chunks: list[str] = []
    snapshots: dict[str, str | None] = {}

    for rel in all_paths:
        b = (before or {}).get(rel)
        a = (after or {}).get(rel)
        if b is None and a is not None:
            if a.get("too_large") or a.get("binary"):
                reason = "binary" if a.get("binary") else f">{max_bytes} bytes ({a.get('size', 0)}B)"
                skipped_files.append(f"{rel} ({reason})")
                notes.append(f"Skipped {rel} ({reason}); content omitted from manifest diff.")
                stat_lines.append(f" {rel} | skipped ({reason})")
                diff_chunks.append(f"diff --manifest a/{rel} b/{rel}\nnew file\n# Skipped {reason}: {rel}\n")
                continue
            created.append(rel)
            files_changed.append(rel)
            new_b = a.get("bytes") or b""
            snapshots[rel] = new_b.decode("utf-8", errors="replace")
            new_lines = snapshots[rel].splitlines(keepends=True)
            udiff = "".join(difflib.unified_diff([], new_lines, fromfile="/dev/null", tofile=f"b/{rel}"))
            stat_lines.append(f" {rel} | +{len(new_lines)} (new)")
            if udiff:
                diff_chunks.append(udiff)
            else:
                diff_chunks.append(f"diff --manifest a/{rel} b/{rel}\nnew empty file\n")
        elif b is not None and a is None:
            deleted.append(rel)
            files_changed.append(rel)
            snapshots[rel] = None
            if b.get("too_large") or b.get("binary") or b.get("bytes") is None:
                reason = "binary" if b.get("binary") else f">{max_bytes} bytes"
                stat_lines.append(f" {rel} | deleted ({reason})")
                diff_chunks.append(f"diff --manifest a/{rel} b/{rel}\ndeleted file\n# Previously skipped ({reason})\n")
            else:
                old_b = b.get("bytes") or b""
                old_lines = old_b.decode("utf-8", errors="replace").splitlines(keepends=True)
                udiff = "".join(difflib.unified_diff(old_lines, [], fromfile=f"a/{rel}", tofile="/dev/null"))
                stat_lines.append(f" {rel} | -{len(old_lines)} (deleted)")
                if udiff:
                    diff_chunks.append(udiff)
        elif b is not None and a is not None:
            if b.get("sha256") is not None and a.get("sha256") is not None:
                same = b.get("sha256") == a.get("sha256") and b.get("size") == a.get("size")
            else:
                same = (
                    b.get("size") == a.get("size")
                    and b.get("mtime_ns") == a.get("mtime_ns")
                    and b.get("sha256") == a.get("sha256")
                    and bool(b.get("binary")) == bool(a.get("binary"))
                    and bool(b.get("too_large")) == bool(a.get("too_large"))
                )
            if same:
                continue
            if a.get("too_large") or a.get("binary"):
                reason = "binary" if a.get("binary") else f">{max_bytes} bytes ({a.get('size', 0)}B)"
                skipped_files.append(f"{rel} ({reason})")
                notes.append(f"Skipped {rel} ({reason}); content omitted from manifest diff.")
                stat_lines.append(f" {rel} | skipped ({reason})")
                diff_chunks.append(f"diff --manifest a/{rel} b/{rel}\n# Skipped {reason}: {rel}\n")
                continue
            modified.append(rel)
            files_changed.append(rel)
            new_b = a.get("bytes") or b""
            snapshots[rel] = new_b.decode("utf-8", errors="replace")
            old_b = b.get("bytes")
            old_lines = old_b.decode("utf-8", errors="replace").splitlines(keepends=True) if old_b is not None else []
            new_lines = snapshots[rel].splitlines(keepends=True)
            udiff = "".join(difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}"))
            added_n = sum(1 for ln in udiff.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
            removed_n = sum(1 for ln in udiff.splitlines() if ln.startswith("-") and not ln.startswith("---"))
            stat_lines.append(f" {rel} | +{added_n}/-{removed_n}")
            if udiff:
                diff_chunks.append(udiff)

    diff_full = "\n".join(diff_chunks)
    added_lines, removed_lines = count_diff_lines(diff_full)
    oos = [f for f in files_changed if allowed and not allow_fn(f, allowed)]
    return {
        "method": "manifest",
        "created": created[:200],
        "modified": modified[:200],
        "deleted": deleted[:200],
        "files_changed": files_changed[:200],
        "deleted_files": deleted[:200],
        "out_of_scope_files": oos,
        "diff_stat": redact.redact_secrets("\n".join(stat_lines[:40])),
        "diff_preview": redact.redact_secrets(diff_full)[:max_diff],
        "lines_added": added_lines,
        "lines_deleted": removed_lines,
        "snapshots": snapshots,
        "skipped_files": [redact.redact_secrets(s) for s in skipped_files[:50]],
        "notes": [redact.redact_secrets(n) for n in notes[:20]],
    }


def _copy_workspace_files(src: Path, dst: Path) -> dict[str, bytes]:
    """Copy non-ignored files from src to dst and return a baseline {rel_posix: bytes} manifest."""
    manifest: dict[str, bytes] = {}
    src_res = src.resolve()
    for root, dirs, files in os.walk(src_res):
        rel_dir = Path(root).relative_to(src_res)
        dirs[:] = [d for d in dirs if d not in SKIP_COPY and not d.endswith(".egg-info")]
        for fn in files:
            if fn.endswith(".pyc"):
                continue
            sp = Path(root) / fn
            try:
                if sp.is_symlink() and not sp.resolve().is_relative_to(src_res):
                    continue
            except OSError:
                continue
            rel = (rel_dir / fn).as_posix() if str(rel_dir) != "." else fn
            dp = dst / rel
            dp.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(sp, dp)
                if sp.stat().st_size <= MAX_MANIFEST_FILE_BYTES and not _is_binary_path(sp):
                    manifest[rel] = sp.read_bytes()
            except OSError:
                pass
    return manifest


def _scan_dir_files(root_dir: Path) -> dict[str, bytes]:
    """Return {rel_posix: bytes} for text files under MAX_MANIFEST_FILE_BYTES (reuses capture_manifest)."""
    snap = capture_manifest(root_dir)
    return {rel: meta["bytes"] for rel, meta in snap.items() if meta.get("bytes") is not None}


class Sandbox:
    """Isolated execution sandbox backed by a git worktree or temp-dir copy fallback."""

    def __init__(
        self,
        workspace_cwd: Path,
        run_id: str,
        agent_id: str,
        kind: str,
        worktree_root: Path,
        agent_cwd: Path,
        branch: str = "",
        base_commit: str = "",
        repo_root: Path | None = None,
        base_manifest: dict[str, bytes] | None = None,
        base_snap: dict[str, dict] | None = None,
        seed_commit: str = "",
    ) -> None:
        self.workspace_cwd = workspace_cwd
        self.run_id = run_id
        self.agent_id = agent_id
        self.kind = kind  # "git" | "copy"
        self.worktree_root = worktree_root
        self.agent_cwd = agent_cwd
        self.branch = branch
        self.base_commit = base_commit
        self.seed_commit = seed_commit or base_commit
        self.repo_root = repo_root
        self.base_manifest = base_manifest or {}
        self.base_snap = base_snap or {}
        self.head_commit = seed_commit or base_commit

    @classmethod
    def create(
        cls,
        workspace_cwd: str | Path,
        run_id: str,
        agent_id: str,
        base_commit: str = "",
        repo_root: Path | None = None,
        dep_branches: list[str] | None = None,
        dep_snapshots: list[dict[str, str | None]] | None = None,
    ) -> "Sandbox":
        ws = Path(workspace_cwd).resolve()
        home = _safe_home_dir()
        if home is not None and ws == home:
            raise ValueError(f"Refusing to use user home directory ({ws}) as a workspace; choose a project subfolder.")
        git_bin = shutil.which("git")
        if repo_root is None and git_bin:
            snap = snapshot_dirty_tree(ws, run_id)
            if snap:
                base_commit, repo_root = snap

        if repo_root and base_commit and git_bin:
            with _repo_lock(repo_root):
                wt_root = (repo_root / ".orch" / "work" / run_id / agent_id).resolve()
                if wt_root.exists():
                    _git(git_bin, ["worktree", "remove", "--force", str(wt_root)], repo_root)
                    _rmtree_win(wt_root)
                wt_root.parent.mkdir(parents=True, exist_ok=True)
                branch = f"orch/{run_id}/{agent_id}"
                res = _git(git_bin, ["worktree", "add", "-B", branch, str(wt_root), base_commit], repo_root)
                for attempt in range(3):
                    if res.returncode == 0:
                        break
                    time.sleep(0.05 * (attempt + 1))
                    _git(git_bin, ["worktree", "prune"], repo_root)
                    res = _git(git_bin, ["worktree", "add", "-B", branch, str(wt_root), base_commit], repo_root)
                if res.returncode == 0:
                    rel_sub = ws.relative_to(repo_root) if ws != repo_root and ws.is_relative_to(repo_root) else Path()
                    ag_cwd = (wt_root / rel_sub).resolve()
                    seed_commit = base_commit
                    applied_any_dep = False
                    for br in (dep_branches or []):
                        if not br:
                            continue
                        vr = _git(git_bin, ["rev-parse", "--verify", br], repo_root)
                        if vr.returncode == 0:
                            mres = _git(
                                git_bin,
                                ["-c", "user.name=agent-orch", "-c", "user.email=orch@local", "merge", "--no-edit", br],
                                wt_root,
                            )
                            if mres.returncode != 0:
                                _git(git_bin, ["merge", "--abort"], wt_root)
                            else:
                                applied_any_dep = True
                    if not applied_any_dep and dep_snapshots:
                        wrote = False
                        for snap_map in dep_snapshots:
                            for rel, val in (snap_map or {}).items():
                                dst = (ag_cwd / rel).resolve()
                                if not dst.is_relative_to(ag_cwd):
                                    continue
                                if val is None:
                                    if dst.is_file():
                                        dst.unlink()
                                        wrote = True
                                else:
                                    dst.parent.mkdir(parents=True, exist_ok=True)
                                    dst.write_text(val, encoding="utf-8")
                                    wrote = True
                        if wrote:
                            _git(git_bin, ["add", "-A", "--", ".", *_EXCLUDE_PATHSPECS], wt_root)
                            _git(
                                git_bin,
                                ["-c", "user.name=agent-orch", "-c", "user.email=orch@local", "commit", "-m", "orch-seed-deps", "--allow-empty"],
                                wt_root,
                            )
                    if dep_branches or dep_snapshots:
                        seed_commit = _git(git_bin, ["rev-parse", "HEAD"], wt_root).stdout.strip() or base_commit
                    return cls(ws, run_id, agent_id, "git", wt_root, ag_cwd, branch=branch, base_commit=base_commit, repo_root=repo_root, seed_commit=seed_commit)

        tmp_root = Path(tempfile.mkdtemp(prefix=f"orch_{run_id}_{agent_id}_")).resolve()
        manifest = _copy_workspace_files(ws, tmp_root)
        if dep_snapshots:
            for snap_map in dep_snapshots:
                for rel, val in (snap_map or {}).items():
                    dst = (tmp_root / rel).resolve()
                    if not dst.is_relative_to(tmp_root):
                        continue
                    if val is None:
                        manifest.pop(rel, None)
                        if dst.is_file():
                            dst.unlink()
                    else:
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        raw_b = val.encode("utf-8")
                        dst.write_bytes(raw_b)
                        manifest[rel] = raw_b
        base_snap = capture_manifest(tmp_root)
        return cls(ws, run_id, agent_id, "copy", tmp_root, tmp_root, base_manifest=manifest, base_snap=base_snap)

    def finalize(self, target_files: list[str] | None = None, max_diff: int = 5000) -> dict:
        """Commit/capture sandbox modifications relative to baseline and return change metrics."""
        allowed = {Path(p).as_posix() for p in (target_files or []) if p}
        if self.kind == "git" and self.repo_root:
            git_bin = shutil.which("git")
            if git_bin and self.worktree_root.exists():
                with _repo_lock(self.repo_root):
                    excl = _add_excludes(self.worktree_root)
                    _git(git_bin, ["add", "-A", "--", ".", *excl], self.worktree_root)
                    st = _git(git_bin, ["status", "--porcelain", "-uall", "--", ".", *excl], self.worktree_root)
                    if st.stdout.strip():
                        _git(
                            git_bin,
                            ["-c", "user.name=agent-orch", "-c", "user.email=orch@local", "commit", "-m", f"orch-{self.agent_id}", "--allow-empty"],
                            self.worktree_root,
                        )
                    base_ref = self.seed_commit or self.base_commit
                    head_res = _git(git_bin, ["rev-parse", "HEAD"], self.worktree_root)
                    self.head_commit = head_res.stdout.strip() or base_ref

                    rel_sub = self.agent_cwd.relative_to(self.worktree_root) if self.agent_cwd != self.worktree_root else Path()
                    prefix = f"{rel_sub.as_posix()}/" if str(rel_sub) != "." else ""

                    names_res = _git(git_bin, ["diff", "--name-status", base_ref, self.head_commit], self.worktree_root)
                    created: list[str] = []
                    modified: list[str] = []
                    changed: list[str] = []
                    deleted: list[str] = []
                    for line in names_res.stdout.splitlines():
                        parts = line.split("\t")
                        if len(parts) < 2:
                            continue
                        code, raw_p = parts[0], parts[-1]
                        rel = Path(raw_p).as_posix().removeprefix(prefix)
                        if any(rel == s or rel.startswith(f"{s}/") for s in SKIP_COPY) or ".egg-info/" in rel or safety.is_opencode_injected_path(self.agent_cwd / rel):
                            continue
                        changed.append(rel)
                        if code.startswith("D"):
                            deleted.append(rel)
                        elif code.startswith("A"):
                            created.append(rel)
                        else:
                            modified.append(rel)

                    oos = [f for f in changed if allowed and not runner._is_path_allowed(f, allowed)]
                    diff_args = ["diff", base_ref, self.head_commit]
                    if changed:
                        diff_args.extend(["--", *changed])
                    diff_full = _git(git_bin, diff_args, self.agent_cwd).stdout if changed else ""
                    stat_txt = _git(git_bin, ["diff", "--stat", base_ref, self.head_commit, "--", *changed], self.agent_cwd).stdout.strip() if changed else ""
                    added_lines, removed_lines = count_diff_lines(diff_full)
                    snapshots = self._snapshot_files(changed, deleted)
                    return {
                        "method": "git",
                        "created": created,
                        "modified": modified,
                        "deleted": deleted,
                        "files_changed": changed,
                        "deleted_files": deleted,
                        "out_of_scope_files": oos,
                        "diff_stat": redact.redact_secrets(stat_txt),
                        "diff_preview": redact.redact_secrets(diff_full)[:max_diff],
                        "lines_added": added_lines,
                        "lines_deleted": removed_lines,
                        "branch": self.branch,
                        "commit": self.head_commit,
                        "snapshots": snapshots,
                        "skipped_files": [],
                        "notes": [],
                    }

        # Copy-sandbox diffing (reuses capture_manifest / diff_manifests)
        before_snap = self.base_snap or {
            k: {
                "size": len(v),
                "mtime_ns": 0,
                "sha256": hashlib.sha256(v).hexdigest(),
                "binary": b"\x00" in v[:2048],
                "too_large": False,
                "bytes": v,
            }
            for k, v in (self.base_manifest or {}).items()
        }
        after_snap = capture_manifest(self.agent_cwd)
        res = diff_manifests(before_snap, after_snap, target_files=target_files, max_diff=max_diff, is_path_allowed=runner._is_path_allowed)
        res["branch"] = ""
        res["commit"] = ""
        return res

    def _snapshot_files(self, changed: list[str], deleted: list[str]) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        del_set = set(deleted)
        for rel in changed:
            if rel in del_set:
                out[rel] = None
                continue
            fp = (self.agent_cwd / rel).resolve()
            if fp.is_relative_to(self.agent_cwd.resolve()) and fp.is_file() and fp.stat().st_size <= 262144:
                try:
                    out[rel] = fp.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    pass
        return out

    def cleanup(self, delete_branch: bool = False) -> None:
        """Remove this sandbox worktree/temp dir safely on Windows."""
        if self.kind == "git" and self.repo_root:
            git_bin = shutil.which("git")
            if git_bin:
                with _repo_lock(self.repo_root):
                    if self.worktree_root.exists():
                        _git(git_bin, ["worktree", "remove", "--force", str(self.worktree_root)], self.repo_root)
                    _rmtree_win(self.worktree_root)
                    _git(git_bin, ["worktree", "prune"], self.repo_root)
                    if delete_branch and self.branch:
                        _git(git_bin, ["branch", "-D", self.branch], self.repo_root)
                return
        _rmtree_win(self.worktree_root)


def git_blob_bytes(repo_root: Path | None, commit: str, rel: str) -> tuple[bool, bytes]:
    """Read raw file bytes from a git commit object (returns (exists, bytes))."""
    if not repo_root or not commit:
        return False, b""
    git_bin = shutil.which("git")
    if not git_bin:
        return False, b""
    norm_rel = Path(rel).as_posix().removeprefix("./")
    proc = subprocess.run(
        [git_bin, "-c", "core.longpaths=true", "show", f"{commit}:{norm_rel}"],
        cwd=repo_root,
        capture_output=True,
    )
    if proc.returncode != 0:
        return False, b""
    return True, proc.stdout


def count_diff_lines(diff_text: str) -> tuple[int, int]:
    """Return (added_lines, removed_lines) from a unified git diff."""
    added = 0
    removed = 0
    for line in (diff_text or "").splitlines():
        if line.startswith(("+++", "---", "diff ", "@@")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed


def cleanup_run(cwd: str | Path, run_id: str) -> None:
    """Remove all remaining worktrees and orch/<run_id>/* branches for a run."""
    p = Path(cwd)
    if not p.is_dir():
        _LOG.warning("cleanup_run skipped; workspace missing: %s", redact.redact_secrets(str(p)))
        return
    repo_root = git_repo_root(p)
    git_bin = shutil.which("git")
    if repo_root and git_bin:
        with _repo_lock(repo_root):
            if not repo_root.is_dir() or not (repo_root / ".git").exists():
                _LOG.warning("cleanup_run skipped before prune; repo missing: %s", redact.redact_secrets(str(repo_root)))
                return
            try:
                run_dir = repo_root / ".orch" / "work" / run_id
                if run_dir.exists():
                    for child in list(run_dir.iterdir()):
                        if repo_root.is_dir() and (repo_root / ".git").exists():
                            _git(git_bin, ["worktree", "remove", "--force", str(child)], repo_root)
                        _rmtree_win(child)
                    _rmtree_win(run_dir)
                if not repo_root.is_dir() or not (repo_root / ".git").exists():
                    _LOG.warning("cleanup_run aborted before worktree prune; repo missing: %s", redact.redact_secrets(str(repo_root)))
                    return
                _git(git_bin, ["worktree", "prune"], repo_root)
                br_res = _git(git_bin, ["for-each-ref", "--format=%(refname:short)", f"refs/heads/orch/{run_id}/"], repo_root)
                for br in br_res.stdout.splitlines():
                    b = br.strip()
                    if b:
                        _git(git_bin, ["branch", "-D", b], repo_root)
                work_root = repo_root / ".orch" / "work"
                if work_root.is_dir() and not any(work_root.iterdir()):
                    _rmtree_win(work_root)
            except OSError as exc:
                _LOG.warning(
                    "cleanup_run stopped after OS error on %s: %s",
                    redact.redact_secrets(str(repo_root)),
                    redact.redact_secrets(str(exc)),
                )
                return


def cleanup_orphaned_worktrees(cwd: str | Path, require_lock: bool = False) -> None:
    """Clean stale .orch/work worktrees and branches left behind by an unexpected crash."""
    if safety.is_locked_by_other(cwd):
        return
    if require_lock and not safety.has_server_lock(cwd):
        return
    p = Path(cwd)
    if not p.is_dir():
        return
    repo_root = git_repo_root(p)
    git_bin = shutil.which("git")
    if not repo_root or not git_bin:
        return
    with _repo_lock(repo_root):
        if not repo_root.is_dir() or not (repo_root / ".git").exists():
            _LOG.warning("cleanup_orphaned_worktrees skipped; repo missing: %s", redact.redact_secrets(str(repo_root)))
            return
        try:
            work_root = repo_root / ".orch" / "work"
            if work_root.is_dir():
                for run_dir in list(work_root.iterdir()):
                    if run_dir.is_dir():
                        cleanup_run(repo_root, run_dir.name)
                if work_root.is_dir() and not any(work_root.iterdir()):
                    _rmtree_win(work_root)
            else:
                if repo_root.is_dir() and (repo_root / ".git").exists():
                    _git(git_bin, ["worktree", "prune"], repo_root)
            if not repo_root.is_dir() or not (repo_root / ".git").exists():
                return
            br_res = _git(git_bin, ["for-each-ref", "--format=%(refname:short)", "refs/heads/orch/"], repo_root)
            for br in br_res.stdout.splitlines():
                b = br.strip()
                if b:
                    _git(git_bin, ["branch", "-D", b], repo_root)
            tmp_dir = repo_root / ".orch" / "tmp"
            if tmp_dir.is_dir():
                _rmtree_win(tmp_dir)
            stale_race = repo_root / ".agent-orch" / "race"
            if stale_race.is_dir():
                _rmtree_win(stale_race)
            stale_partial = repo_root / ".orch" / "partial"
            if stale_partial.is_dir():
                _rmtree_win(stale_partial)
        except OSError as exc:
            _LOG.warning(
                "cleanup_orphaned_worktrees stopped after OS error on %s: %s",
                redact.redact_secrets(str(repo_root)),
                redact.redact_secrets(str(exc)),
            )
            return


MAX_PARTIAL_BYTES = 200 * 1024


def persist_partial_work(
    ws: str | Path,
    run_id: str,
    agent_id: str,
    workdir: str | Path,
    changed: list[str],
    deleted: list[str],
    diff_preview: str = "",
    max_diff_bytes: int = MAX_PARTIAL_BYTES,
) -> dict:
    """Persist redacted partial files + diff before sandbox cleanup on timeout/limit failure."""
    ws_root = Path(ws).resolve()
    p_root = ws_root / ".orch" / "partial" / str(run_id) / str(agent_id)
    files_dir = p_root / "files"
    if p_root.exists():
        _rmtree_win(p_root)
    if not changed and not deleted:
        return {"count": 0, "files": [], "deleted": [], "diff_preview": "", "truncated": False}

    files_dir.mkdir(parents=True, exist_ok=True)
    work_root = Path(workdir).resolve()
    del_set = {Path(d).as_posix().lstrip("/") for d in (deleted or []) if d}
    kept: list[str] = []
    total_b = 0
    truncated = False

    for rel in changed or []:
        norm = Path(str(rel)).as_posix().lstrip("/")
        if not norm or norm.startswith("..") or norm in del_set:
            continue
        sp = (work_root / norm).resolve()
        if not sp.is_relative_to(work_root) or not sp.is_file():
            continue
        sz = sp.stat().st_size
        if total_b + sz > max_diff_bytes:
            truncated = True
            continue
        dp = (files_dir / norm).resolve()
        if not dp.is_relative_to(files_dir.resolve()):
            continue
        dp.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = sp.read_bytes()
        try:
            txt = redact.redact_secrets(raw_bytes.decode("utf-8"))
            dp.write_text(txt, encoding="utf-8")
            total_b += len(txt.encode("utf-8"))
        except UnicodeDecodeError:
            dp.write_bytes(raw_bytes)
            total_b += sz
        kept.append(norm)

    safe_diff = redact.redact_secrets(diff_preview or "")[:max_diff_bytes]
    (p_root / "diff.patch").write_text(safe_diff, encoding="utf-8")
    manifest = {
        "run_id": run_id,
        "agent_id": agent_id,
        "files": kept,
        "deleted": sorted(del_set),
        "count": len(kept) + len(del_set),
        "total_bytes": total_b,
        "truncated": truncated,
        "diff_preview": safe_diff[:4000],
    }
    (p_root / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def apply_partial_work(ws: str | Path, target_dir: str | Path, run_id: str, agent_id: str) -> dict:
    """Restore persisted partial work into a freshly created sandbox directory safely."""
    ws_root = Path(ws).resolve()
    p_root = ws_root / ".orch" / "partial" / str(run_id) / str(agent_id)
    mp = p_root / "manifest.json"
    if not mp.is_file():
        return {"applied": [], "deleted": []}
    manifest = json.loads(mp.read_text(encoding="utf-8"))
    files_root = (p_root / "files").resolve()
    tgt_root = Path(target_dir).resolve()
    applied: list[str] = []
    deleted_out: list[str] = []

    for rel in manifest.get("files") or []:
        norm = Path(str(rel)).as_posix().lstrip("/")
        if not norm or norm.startswith(".."):
            continue
        sp = (files_root / norm).resolve()
        dp = (tgt_root / norm).resolve()
        if not sp.is_relative_to(files_root) or not dp.is_relative_to(tgt_root) or not sp.is_file():
            continue
        dp.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sp, dp)
        applied.append(norm)

    for rel in manifest.get("deleted") or []:
        norm = Path(str(rel)).as_posix().lstrip("/")
        if not norm or norm.startswith(".."):
            continue
        dp = (tgt_root / norm).resolve()
        if dp.is_relative_to(tgt_root) and dp.is_file():
            dp.unlink()
            deleted_out.append(norm)
    return {"applied": applied, "deleted": deleted_out}


def cleanup_partial_work(ws: str | Path, run_id: str = "", agent_id: str = "") -> None:
    """Remove persisted partial work directory for an agent, run, or entire workspace."""
    base = Path(ws).resolve() / ".orch" / "partial"
    if run_id and agent_id:
        tgt = base / str(run_id) / str(agent_id)
    elif run_id:
        tgt = base / str(run_id)
    else:
        tgt = base
    if tgt.is_dir():
        _rmtree_win(tgt)


DEFAULT_RETENTION = {
    "logs_days": 14,
    "outputs_days": 14,
    "backups_days": 30,
    "attachments_days": 7,
}


def retention_config(cfg: dict | None = None) -> dict[str, int]:
    """Read artifact retention periods (days) from config.yaml with safe defaults."""
    c = cfg if cfg is not None else runner.load_config()
    raw = c.get("retention") if isinstance(c.get("retention"), dict) else {}
    out: dict[str, int] = {}
    for k, dv in DEFAULT_RETENTION.items():
        val = raw.get(k, dv)
        try:
            out[k] = max(0, int(dv if val is None else val))
        except (TypeError, ValueError):
            out[k] = dv
    return out


def _dir_size_and_latest_mtime(target: Path) -> tuple[int, float]:
    """Return total byte size and newest mtime across files inside target (or target itself)."""
    if target.is_file():
        st = target.stat()
        return int(st.st_size), float(st.st_mtime)
    total = 0
    latest = float(target.stat().st_mtime)
    for root, _, files in os.walk(target):
        for fn in files:
            fp = Path(root) / fn
            try:
                st = fp.stat()
                total += int(st.st_size)
                latest = max(latest, float(st.st_mtime))
            except OSError:
                pass
    return total, latest


def clean_workspace(
    cwd: str | Path,
    apply: bool = False,
    ack_runs: list[str] | set[str] | None = None,
    cfg: dict | None = None,
) -> dict:
    """Inspect or delete expired .orch/ and .agent-orch/ artifacts honoring retention and unapplied backup protection."""
    ws = Path(cwd).expanduser().resolve()
    orch_dir = (ws / ".orch").resolve()
    ao_dir = (ws / ".agent-orch").resolve()
    ret = retention_config(cfg)
    now = time.time()

    acknowledged: set[str] = {str(r).strip() for r in (ack_runs or []) if str(r).strip()}
    sess_file = ao_dir / "session.json"
    if sess_file.is_file():
        try:
            sdata = json.loads(sess_file.read_text(encoding="utf-8"))
            if isinstance(sdata, dict):
                cur_run = str(sdata.get("run_id") or "").strip()
                out_sec = sdata.get("output") if isinstance(sdata.get("output"), dict) else {}
                if cur_run and out_sec.get("applied"):
                    acknowledged.add(cur_run)
                for r in sdata.get("applied_runs") or []:
                    if str(r).strip():
                        acknowledged.add(str(r).strip())
                for r in sdata.get("acknowledged_runs") or []:
                    if str(r).strip():
                        acknowledged.add(str(r).strip())
        except (OSError, ValueError):
            pass

    def _safe_under_allowed(cand: Path) -> bool:
        try:
            rc = cand.resolve()
        except OSError:
            return False
        if orch_dir.exists() and rc.is_relative_to(orch_dir) and rc != orch_dir:
            return True
        if ao_dir.exists() and (
            rc.is_relative_to(ao_dir / "logs")
            or rc.is_relative_to(ao_dir / "outputs")
        ):
            return rc not in (ao_dir, ao_dir / "logs", ao_dir / "outputs")
        return False

    candidates: list[dict] = []
    protected_backups: list[dict] = []

    def _consider(kind: str, target: Path, max_days: int, run_id: str = "") -> None:
        if not target.exists() or not _safe_under_allowed(target):
            return
        sz, latest_mtime = _dir_size_and_latest_mtime(target)
        age_days = max(0.0, (now - latest_mtime) / 86400.0)
        rel = target.resolve().relative_to(ws).as_posix()
        if kind == "backups":
            ack_marker = (target / ".acknowledged").is_file() or (target / ".applied").is_file()
            is_acked = bool(run_id and run_id in acknowledged) or ack_marker
            if not is_acked:
                protected_backups.append({
                    "path": rel,
                    "run_id": run_id,
                    "bytes": sz,
                    "age_days": round(age_days, 2),
                    "reason": "backup belongs to unapplied/unacknowledged run",
                })
                return
        if age_days >= float(max_days):
            candidates.append({
                "kind": kind,
                "path": rel,
                "abs_path": str(target.resolve()),
                "bytes": sz,
                "age_days": round(age_days, 2),
            })

    logs_dir = ao_dir / "logs"
    if logs_dir.is_dir():
        for entry in sorted(logs_dir.iterdir()):
            if entry.is_file():
                _consider("logs", entry, ret["logs_days"])

    for out_dir in (orch_dir / "outputs", orch_dir / "partial", ao_dir / "outputs"):
        if out_dir.is_dir():
            for entry in sorted(out_dir.iterdir()):
                _consider("outputs", entry, ret["outputs_days"])

    att_dir = orch_dir / "attachments"
    if att_dir.is_dir():
        for entry in sorted(att_dir.iterdir()):
            _consider("attachments", entry, ret["attachments_days"])

    bak_dir = orch_dir / "backup"
    if bak_dir.is_dir():
        for entry in sorted(bak_dir.iterdir()):
            if entry.is_dir():
                _consider("backups", entry, ret["backups_days"], run_id=entry.name)

    deleted: list[dict] = []
    errors: list[str] = []
    reclaimed = 0
    if apply:
        for item in candidates:
            tgt = Path(item["abs_path"])
            if not _safe_under_allowed(tgt):
                continue
            try:
                if tgt.is_dir():
                    _rmtree_win(tgt)
                elif tgt.is_file():
                    tgt.unlink(missing_ok=True)
                deleted.append({"kind": item["kind"], "path": item["path"], "bytes": item["bytes"], "age_days": item["age_days"]})
                reclaimed += int(item["bytes"])
            except OSError as exc:
                errors.append(f"{item['path']}: {redact.redact_secrets(str(exc))}")

    public_candidates = [{"kind": c["kind"], "path": c["path"], "bytes": c["bytes"], "age_days": c["age_days"]} for c in candidates]
    return {
        "dry_run": not apply,
        "cwd": str(ws),
        "retention": ret,
        "would_delete": public_candidates if not apply else [],
        "deleted": deleted,
        "protected_backups": protected_backups,
        "reclaimed_bytes": reclaimed if apply else sum(c["bytes"] for c in candidates),
        "errors": errors,
    }

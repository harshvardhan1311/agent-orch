"""Run test verification and write docs/VERIFICATION.md with repo and tool provenance."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent


def _cmd_out(cmd: list[str], cwd: Path = ROOT, timeout: int = 15) -> str:
    try:
        res = subprocess.run(
            cmd,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        txt = (res.stdout or res.stderr or "").strip()
        return txt
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unavailable ({exc})"


def _parse_summary(output: str) -> dict[str, int]:
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    summary_lines = [ln for ln in output.splitlines() if re.search(r"\b(?:passed|failed|errors?|skipped)\b", ln)]
    tail = summary_lines[-1] if summary_lines else ""
    for key, pat in (
        ("passed", r"(\d+)\s+passed"),
        ("failed", r"(\d+)\s+failed"),
        ("errors", r"(\d+)\s+errors?"),
        ("skipped", r"(\d+)\s+skipped"),
    ):
        m = re.search(pat, tail)
        if m:
            counts[key] = int(m.group(1))
    return counts


def _parse_durations(output: str) -> list[str]:
    lines = output.splitlines()
    captured: list[str] = []
    in_dur = False
    for ln in lines:
        if "slowest" in ln and "durations" in ln:
            in_dur = True
            captured.append(ln.strip())
            continue
        if in_dur:
            if not ln.strip() or ln.startswith("="):
                if len(captured) > 1:
                    break
                continue
            captured.append(ln.rstrip())
    return captured[:20]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify agent-orch and write docs/VERIFICATION.md")
    parser.add_argument("--fast", action="store_true", help="Run fast unit tier (-m unit) instead of full non-live suite")
    parser.add_argument("--out", default="docs/VERIFICATION.md", help="Output markdown path relative to repo root")
    parser.add_argument("--no-fake", action="store_true", help="Keep ORCH_FAKE unset / as provided instead of defaulting to 1")
    args = parser.parse_args(argv)

    commit_hash = _cmd_out(["git", "rev-parse", "--short", "HEAD"])
    branch = _cmd_out(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    status_out = _cmd_out(["git", "status", "--porcelain"])
    dirty_lines = [ln for ln in status_out.splitlines() if ln.strip()]
    dirty = bool(dirty_lines)

    env = os.environ.copy()
    if not args.no_fake and "ORCH_FAKE" not in env:
        env["ORCH_FAKE"] = "1"
        orch_fake_label = "1 (defaulted by verify.py)"
    else:
        orch_fake_label = env.get("ORCH_FAKE", "<unset>")

    py_ver = platform.python_version()
    os_ver = f"{platform.system()} {platform.release()} ({platform.platform()})"
    git_ver = _cmd_out(["git", "--version"])
    opencode_bin = shutil.which("opencode") or "opencode"
    opencode_ver = _cmd_out([opencode_bin, "--version"])

    py_exe = sys.executable
    pytest_cmd = [
        py_exe,
        "-m",
        "pytest",
        "-m",
        "unit" if args.fast else "not live",
        "-q",
        "--durations=15",
        "-W",
        "error::pytest.PytestUnhandledThreadExceptionWarning",
    ]
    cmd_str = " ".join(pytest_cmd)

    t0 = datetime.now(timezone.utc)
    proc = subprocess.run(
        pytest_cmd,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    elapsed_sec = (datetime.now(timezone.utc) - t0).total_seconds()
    combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    counts = _parse_summary(combined)
    durations = _parse_durations(combined)

    tests_ok = proc.returncode == 0 and counts["failed"] == 0 and counts["errors"] == 0
    if dirty:
        verdict = "DIRTY"
    elif tests_ok:
        verdict = "PASS"
    else:
        verdict = "FAIL"

    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out_path = (ROOT / args.out).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    md_lines = [
        "# Verification Report",
        "",
        f"- **Verdict:** `{verdict}`" + (" (refused PASS because working tree had uncommitted changes)" if dirty else ""),
        f"- **Timestamp (UTC):** `{ts}`",
        f"- **Branch / Commit:** `{branch}` @ `{commit_hash}`",
        f"- **Dirty working tree:** `{str(dirty).lower()}` ({len(dirty_lines)} changed/untracked path(s))",
        f"- **Command:** `{cmd_str}`",
        f"- **ORCH_FAKE:** `{orch_fake_label}`",
        f"- **Duration:** `{elapsed_sec:.2f}s`",
        f"- **Counts:** passed=`{counts['passed']}`, failed=`{counts['failed']}`, errors=`{counts['errors']}`, skipped=`{counts['skipped']}` (pytest exit `{proc.returncode}`)",
        "",
        "## Environment",
        "",
        f"- **Python:** `{py_ver}` (`{sys.executable}`)",
        f"- **OS:** `{os_ver}`",
        f"- **Git:** `{git_ver}`",
        f"- **OpenCode:** `{opencode_ver}`",
        "",
        "## Slowest Tests",
        "",
        "```text",
        *(durations or ["(no durations reported)"]),
        "```",
    ]
    if dirty_lines:
        md_lines.extend([
            "",
            "## Dirty Tree Entries Seen Before Verification",
            "",
            "```text",
            *dirty_lines[:50],
            "```",
        ])
    if not tests_ok:
        md_lines.extend([
            "",
            "## Pytest Tail",
            "",
            "```text",
            *combined.splitlines()[-40:],
            "```",
        ])

    out_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    print(f"[verify] Verdict={verdict} commit={commit_hash} dirty={dirty} passed={counts['passed']} failed={counts['failed']} errors={counts['errors']} -> {out_path}")
    if dirty:
        return 2
    return 0 if tests_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())

import sys

if sys.version_info < (3, 11):
    sys.stderr.write(
        f"agent-orch MCP server requires Python 3.11 or newer (found {sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}).\n"
    )
    raise SystemExit(1)

import json
from pathlib import Path
import shutil
import time

try:
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError:
    from mcp.server.mcpserver import MCPServer as FastMCP

import plan_engine
import runner
import safety

mcp = FastMCP("agent-orch")


def _touch_mcp_heartbeat(cwd: str | None = None) -> None:
    """Record MCP activity timestamp without printing to stdout."""
    roots = [Path(__file__).resolve().parent]
    if cwd and Path(cwd).is_dir():
        roots.append(Path(cwd).resolve())
    for root in roots:
        try:
            hb = root / ".agent-orch" / "mcp_heartbeat.json"
            hb.parent.mkdir(parents=True, exist_ok=True)
            hb.write_text(json.dumps({"ts": time.time(), "source": "mcp"}), encoding="utf-8")
        except OSError:
            pass


def _compact_node(n: dict) -> dict:
    """Flatten a plan node plus its worker receipt into a log-free summary."""
    r = n.get("result") or {}
    return {
        "id": n.get("id"),
        "title": n.get("title"),
        "slot": n.get("slot"),
        "tier": n.get("tier"),
        "status": n.get("status"),
        "task_id": n.get("task_id"),
        "target_files": n.get("target_files") or [],
        "depends_on": n.get("depends_on") or [],
        "duration_sec": r.get("duration_sec"),
        "files_changed": r.get("files_changed") or [],
        "out_of_scope_files": r.get("out_of_scope_files") or [],
        "verify_exit_code": r.get("verify_exit_code"),
        "verify_error_tail": r.get("verify_error_tail") or "",
    }


@mcp.tool()
def list_workers() -> dict:
    """Return configured worker tiers, attach_url, and whether opencode is available on PATH."""
    _touch_mcp_heartbeat()
    cfg = runner.load_config()
    opencode_bin = cfg.get("opencode_bin", "opencode")
    resolved = shutil.which(opencode_bin)
    return {
        "tiers": cfg.get("tiers", {}),
        "limits": safety.runtime_limits(cfg),
        "attach_url": str(cfg.get("attach_url", "")),
        "opencode_found": bool(resolved),
        "opencode_path": resolved or "",
    }


@mcp.tool()
def dispatch_worker(
    task_spec: str,
    cwd: str,
    tier: str = "fast",
    target_files: list[str] | None = None,
    verify_cmd: str = "",
) -> dict:
    """Delegate a coding task to a local OpenCode worker and return a compact execution receipt."""
    _touch_mcp_heartbeat(cwd)
    files = list(target_files) if target_files else None
    return runner.run_worker(
        task_spec=task_spec,
        cwd=cwd,
        tier=tier,
        target_files=files,
        verify_cmd=verify_cmd,
    )


@mcp.tool()
def inspect_task(cwd: str, task_id: str, tail_lines: int = 80) -> str:
    """Return the last tail_lines lines from a worker task log."""
    _touch_mcp_heartbeat(cwd)
    return runner.read_task_log(cwd=cwd, task_id=task_id, tail_lines=tail_lines)


@mcp.tool()
def dispatch_plan(
    vague_prompt: str,
    cwd: str,
    nodes: list[dict] | None = None,
    max_parallel: int = 3,
    wait: bool = True,
) -> dict:
    """Decompose a vague prompt into a subtask DAG, run it, and return a compact plan summary."""
    _touch_mcp_heartbeat(cwd)
    plan = plan_engine.submit_plan(
        cwd=cwd,
        nodes=list(nodes) if nodes else None,
        vague_prompt=vague_prompt,
        max_parallel=max_parallel,
    )
    plan_id = plan["plan_id"]
    if wait:
        deadline = time.monotonic() + int(runner.load_config().get("timeout_sec", 180)) * 2
        while time.monotonic() < deadline:
            current = plan_engine.get_plan(cwd, plan_id)
            if current is not None and current.get("status") not in ("planning", "running"):
                plan = current
                break
            time.sleep(1.0)
        else:
            plan = plan_engine.get_plan(cwd, plan_id) or plan
    return {
        "plan_id": plan_id,
        "status": plan.get("status"),
        "prompt": plan.get("prompt") or vague_prompt,
        "nodes": [_compact_node(n) for n in plan.get("nodes") or []],
    }


@mcp.tool()
def inspect_plan(cwd: str, plan_id: str) -> dict:
    """Return compact plan status with per-node status, result summary, and last 30 log lines."""
    _touch_mcp_heartbeat(cwd)
    plan = plan_engine.get_plan(cwd, plan_id)
    if plan is None:
        return {"error": "plan not found"}
    nodes = [
        _compact_node(n) | {"log_tail": "\n".join((n.get("log_tail") or "").splitlines()[-30:])}
        for n in plan.get("nodes") or []
    ]
    return {
        "plan_id": plan.get("plan_id"),
        "status": plan.get("status"),
        "prompt": plan.get("prompt"),
        "cwd": plan.get("cwd"),
        "created_at": plan.get("created_at"),
        "max_parallel": plan.get("max_parallel"),
        "nodes": nodes,
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")

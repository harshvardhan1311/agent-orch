"""Plan engine: decompose prompts into DAG subtasks and execute dependency waves."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
from pathlib import Path
import re
import threading
import time
import uuid
from typing import Callable

import failover
import redact
import runner
import safety

_LOG = logging.getLogger("agent_orch.plan_engine")
_SEEN_PLAN_ERRS: set[str] = set()

SLOTS = ("c", "b", "d")
FAILED = {
    safety.AgentStatus.FAIL.value,
    safety.AgentStatus.ERROR.value,
    safety.AgentStatus.TIMEOUT.value,
    safety.AgentStatus.BLOCKED.value,
    safety.AgentStatus.STOPPED.value,
}
LOCK = threading.Lock()


def _limits() -> dict[str, int]:
    """Read unified runtime caps from safety.runtime_limits()."""
    return safety.runtime_limits(runner.load_config())
PROMPT_TMPL = (
    "Decompose this vague coding request into 2-4 scoped subtasks forming a dependency DAG.\n"
    "Workspace files (relative):\n{files}\n\n"
    "Request: {prompt}\n\n"
    "Return ONLY a JSON array (no prose, no markdown fences). Each element has keys: id (n1..n4), title,\n"
    'tier ("fast" for routine code/tests/boilerplate, "reasoning" for tricky logic/concurrency/architecture),\n'
    "task_spec (self-contained instructions), target_files (list of relative paths), verify_cmd (concrete shell\n"
    "command proving success), depends_on (list of earlier ids)."
)


def _plans_dir(cwd: str) -> Path:
    return Path(cwd).resolve() / ".agent-orch" / "plans"


def _load(cwd: str, plan_id: str) -> dict | None:
    with LOCK:
        try:
            p = _plans_dir(cwd) / f"{plan_id}.json"
            return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
        except (OSError, ValueError):
            return None


def _save(cwd: str, plan: dict) -> None:
    with LOCK:
        d = _plans_dir(cwd)
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"{plan['plan_id']}.{uuid.uuid4().hex[:6]}.tmp"
        tmp.write_text(json.dumps(plan, indent=2), encoding="utf-8")
        tmp.replace(d / f"{plan['plan_id']}.json")


def _node(item: dict, i: int, runtime: bool = False) -> dict:
    n = {
        "id": f"n{i + 1}",
        "title": str(item.get("title") or f"subtask {i + 1}")[:120],
        "tier": "fast" if str(item.get("tier", "")).lower() == "fast" else "reasoning",
        "verify_cmd": str(item.get("verify_cmd") or ""),
        "task_spec": str(item.get("task_spec") or item.get("title") or ""),
        "target_files": [str(f) for f in item.get("target_files") or [] if isinstance(f, (str, Path))],
        "depends_on": [str(d) for d in item.get("depends_on") or [] if isinstance(d, str)],
    }
    if runtime:
        n.update(slot=SLOTS[i % 3], task_id=uuid.uuid4().hex[:8], status="pending", attempts=0, result=None)
    return n


def _parse_nodes(text: str) -> list[dict]:
    raw = re.sub(r"```[a-zA-Z]*", "", text).strip()
    m = re.search(r"\[.*\]", raw, re.S)
    data = json.loads(m.group(0) if m else raw)
    nodes = [_node(x, i) for i, x in enumerate(data if isinstance(data, list) else []) if i < 4 and isinstance(x, dict)]
    valid_ids = {m_node["id"] for m_node in nodes}
    for n in nodes:
        n["depends_on"] = [d for d in n["depends_on"] if d in valid_ids and d != n["id"]]
    return nodes if len(nodes) >= 2 else []


def decompose_prompt(vague_prompt: str, cwd: str) -> list[dict]:
    """Ask the reasoning model to split vague_prompt into 2-4 scoped DAG subtasks."""
    fb = [_node({"title": vague_prompt[:80] or "task", "tier": "reasoning", "task_spec": vague_prompt}, 0)]
    try:
        cfg = runner.load_config()
        model = cfg.get("tiers", {}).get("reasoning", "")
        files = "\n".join(runner.repo_files(cwd)) or "(empty workspace)"
        out = runner.run_prompt(PROMPT_TMPL.format(files=files, prompt=vague_prompt), cwd=cwd, model=model, timeout=90)
        parsed = _parse_nodes(out)
        if not parsed:
            safe_msg = redact.redact_secrets("Planner returned fewer than 2 valid sections; using single-task fallback.")
            if safe_msg not in _SEEN_PLAN_ERRS:
                _SEEN_PLAN_ERRS.add(safe_msg)
                _LOG.warning("plan_engine.decompose_prompt: %s", safe_msg)
            fb[0]["degraded_reason"] = safe_msg
            return fb
        return parsed
    except Exception as exc:
        safe_msg = redact.redact_secrets(f"Planner decompose fallback ({type(exc).__name__}: {exc})")
        if safe_msg not in _SEEN_PLAN_ERRS:
            _SEEN_PLAN_ERRS.add(safe_msg)
            _LOG.warning("plan_engine.decompose_prompt failed: %s", safe_msg)
        fb[0]["degraded_reason"] = safe_msg
        return fb


def execute_dag(
    nodes: list[dict],
    max_parallel: int,
    run_fn: Callable[[dict], dict | None],
    cancel_event: threading.Event | None = None,
    on_update: Callable[[dict], None] | None = None,
    on_error: Callable[[Exception], None] | None = None,
) -> list[dict]:
    """Unified DAG wave scheduler handling upstream blocks, cycle detection, and cancellation."""
    if not nodes:
        return nodes
    with ThreadPoolExecutor(max_workers=max(1, int(max_parallel or 1))) as pool:
        while not (cancel_event and cancel_event.is_set()):
            statuses = {n["id"]: n.get("status") for n in nodes}
            known_ids = set(statuses.keys())
            progressed = False

            for n in nodes:
                if n.get("status") != "pending":
                    continue
                deps = n.get("depends_on") or []
                if any(d not in known_ids for d in deps):
                    n["status"] = "blocked"
                    n["result"] = {"status": "blocked", "error": "Unknown upstream dependency"}
                    if on_update:
                        on_update(n)
                    progressed = True
                elif any(statuses.get(d) in FAILED for d in deps):
                    n["status"] = "blocked"
                    n["result"] = {"status": "blocked", "error": "Blocked because an upstream dependency did not pass."}
                    if on_update:
                        on_update(n)
                    progressed = True

            statuses = {n["id"]: n.get("status") for n in nodes}
            ready = [
                n for n in nodes
                if n.get("status") == "pending" and all(statuses.get(d) == "pass" for d in (n.get("depends_on") or []))
            ]
            if not ready:
                still_pending = [n for n in nodes if n.get("status") == "pending"]
                if still_pending:
                    # Cycle detected (or unresolvable pending subgraph)
                    for n in still_pending:
                        n["status"] = "blocked"
                        n["result"] = {"status": "blocked", "error": "Dependency cycle detected in DAG."}
                        if on_update:
                            on_update(n)
                elif progressed:
                    continue
                break

            for n in ready:
                n["status"] = "running"
                if on_update:
                    on_update(n)

            futures = {pool.submit(run_fn, n): n for n in ready}
            for fut in as_completed(futures):
                node = futures[fut]
                try:
                    res = fut.result()
                    if isinstance(res, dict):
                        st = res.get("status")
                        node["status"] = st if st in ("pass", "fail", "error", "timeout", "stopped", "blocked") else "fail"
                        node["result"] = res
                    elif node.get("status") == "running":
                        node["status"] = "pass"
                except Exception as exc:
                    node["status"] = "error"
                    node["result"] = {"status": "error", "error": str(exc)}
                    if on_error:
                        on_error(exc)
                if on_update:
                    on_update(node)

    for n in nodes:
        if n.get("status") in ("pending", "running"):
            n["status"] = "stopped" if (cancel_event and cancel_event.is_set()) else "blocked"
            n["result"] = {"status": n["status"]}
            if on_update:
                on_update(n)
    return nodes


def _worker(cwd: str, n: dict) -> dict:
    try:
        return runner.run_worker(
            n.get("task_spec", ""),
            cwd,
            n.get("tier", "fast"),
            n.get("target_files") or None,
            n.get("verify_cmd", ""),
            task_id=n["task_id"],
        )
    except Exception as exc:
        return {"task_id": n.get("task_id"), "status": "error", "error": str(exc)}


def _run_waves(cwd: str, plan_id: str, vague_prompt: str = "") -> None:
    plan = _load(cwd, plan_id)
    if not plan:
        return
    deg_notes: list[dict] = list(plan.get("degraded") or [])
    if vague_prompt and plan.get("status") == "planning":
        raw_nodes = decompose_prompt(vague_prompt, cwd)
        for rn in raw_nodes:
            if rn.get("degraded_reason"):
                deg_notes.append({"source": "plan_engine", "message": rn["degraded_reason"]})
        plan["nodes"] = [_node(n, i, runtime=True) for i, n in enumerate(raw_nodes)]
    if r_warn := redact.redaction_degraded_warning():
        deg_notes.append({"source": "redact", "message": r_warn})
    plan["degraded"], plan["degraded_count"] = redact.merge_degraded_items([], deg_notes)
    nodes = plan["nodes"]
    plan["status"] = "running"
    _save(cwd, plan)

    lim = _limits()
    execute_dag(
        nodes=nodes,
        max_parallel=max(1, min(lim["max_parallel_agents"], int(plan.get("max_parallel") or lim["max_parallel_agents"]))),
        run_fn=lambda n: _worker(cwd, n),
        on_update=lambda _n: _save(cwd, plan),
    )

    for n in nodes:
        res = n.get("result") or {}
        for d in res.get("degraded") or []:
            deg_notes.append(d)
    if r_warn := redact.redaction_degraded_warning():
        deg_notes.append({"source": "redact", "message": r_warn})
    plan["degraded"], plan["degraded_count"] = redact.merge_degraded_items(plan.get("degraded"), deg_notes)
    plan["status"] = "pass" if nodes and all(n.get("status") == "pass" for n in nodes) else "fail"
    _save(cwd, plan)


def submit_plan(cwd: str, nodes: list[dict] | None = None, vague_prompt: str = "", max_parallel: int | None = None) -> dict:
    """Create a plan, persist it, and run decompose (if needed) plus DAG waves in a daemon thread."""
    lim = _limits()
    eff_parallel = max(1, min(lim["max_parallel_agents"], int(max_parallel or lim["max_parallel_agents"])))
    plan_id, root = uuid.uuid4().hex[:8], str(Path(cwd).resolve())
    plan = {
        "plan_id": plan_id,
        "cwd": root,
        "prompt": vague_prompt,
        "max_parallel": eff_parallel,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "nodes": [_node(n, i, runtime=True) for i, n in enumerate(nodes or [])],
        "degraded": [],
        "degraded_count": 0,
        "status": "planning" if vague_prompt and not nodes else "running",
    }
    _save(root, plan)
    threading.Thread(target=_run_waves, args=(root, plan_id, vague_prompt), daemon=True).start()
    return plan


def list_plans(cwd: str) -> list[dict]:
    """List saved plans, newest first by created_at."""
    d = _plans_dir(cwd)
    if not d.is_dir():
        return []
    plans = [p for p in (_load(cwd, f.stem) for f in sorted(d.glob("*.json"))) if p]
    return sorted(plans, key=lambda p: p.get("created_at") or "", reverse=True)


def get_plan(cwd: str, plan_id: str) -> dict | None:
    """Load a plan and attach the live worker log tail to every node."""
    plan, root = _load(cwd, plan_id), str(Path(cwd).resolve())
    for n in (plan or {}).get("nodes") or []:
        n["log_tail"] = runner.read_task_log(root, n["task_id"], tail_lines=80) if n.get("task_id") else ""
    return plan


def retry_node(cwd: str, plan_id: str, node_id: str, tier: str = "reasoning", instruction: str = "") -> dict | None:
    """Requeue a node with a fresh task_id, unblock downstream nodes, and relaunch the wave runner."""
    plan, root = _load(cwd, plan_id), str(Path(cwd).resolve())
    nodes = (plan or {}).get("nodes") or []
    target = next((n for n in nodes if n.get("id") == node_id), None)
    if not target:
        return None
    lim = _limits()
    rcfg = failover.get_retry_config()
    attempts = int(target.get("attempts") or 0)
    if attempts >= lim["max_retries"]:
        raise ValueError(f"Max retries ({lim['max_retries']}) reached for node {node_id}")
    total_attempts = sum(int(n.get("attempts") or 0) for n in nodes)
    if total_attempts >= int(rcfg.get("max_retries_per_run", 8)):
        raise ValueError(f"Max retries per run ({rcfg['max_retries_per_run']}) reached for plan {plan_id}")
    extra = f"Retry instruction: {instruction.strip()}" if instruction.strip() else ""
    if target.get("task_id"):
        extra = f"{extra}\nPrevious failure tail:\n{runner.read_task_log(root, target['task_id'], tail_lines=40)}".strip()
    target.update(task_id=uuid.uuid4().hex[:8], tier=tier, status="pending", attempts=int(target.get("attempts") or 0) + 1, result=None)
    if extra:
        target["task_spec"] = f"{target.get('task_spec', '')}\n\n{extra}".strip()
    frontier, downstream = {node_id}, set()
    while frontier:
        downstream = downstream | frontier
        frontier = {n["id"] for n in nodes if set(n.get("depends_on") or []) & frontier} - downstream
    for n in [n for n in nodes if n.get("id") in downstream and n.get("status") == "blocked"]:
        n.update(status="pending", result=None)
    plan.update(status="running")
    _save(cwd, plan)
    threading.Thread(target=_run_waves, args=(root, plan_id), daemon=True).start()
    return plan

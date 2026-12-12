"""Plan engine: decompose vague prompts into DAG subtasks and run them in dependency waves."""
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
import json, re, shutil, subprocess, threading, time, uuid
import runner

SKIP = {".git", ".venv", "__pycache__", ".agent-orch", "node_modules"}; SLOTS = ("c", "b", "d")
FAILED = {"fail", "error", "timeout", "blocked"}; LOCK = threading.Lock()
PROMPT_TMPL = (
    "Decompose this vague coding request into 2-4 scoped subtasks forming a dependency DAG.\nWorkspace files (relative):\n{files}\n\n"
    "Request: {prompt}\n\nReturn ONLY a JSON array (no prose, no markdown fences). Each element has keys: id (n1..n4), title,\n"
    "tier (\"fast\" for routine code/tests/boilerplate, \"reasoning\" for tricky logic/concurrency/architecture),\n"
    "task_spec (self-contained instructions), target_files (list of relative paths), verify_cmd (concrete shell\ncommand proving success), depends_on (list of earlier ids)."
)

def _plans_dir(cwd: str) -> Path: return Path(cwd).resolve() / ".agent-orch" / "plans"

def _load(cwd: str, plan_id: str) -> dict | None:
    with LOCK:
        try: p = _plans_dir(cwd) / f"{plan_id}.json"; return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
        except (OSError, ValueError): return None

def _save(cwd: str, plan: dict) -> None:
    with LOCK:
        d = _plans_dir(cwd); d.mkdir(parents=True, exist_ok=True); tmp = d / f"{plan['plan_id']}.{uuid.uuid4().hex[:6]}.tmp"
        tmp.write_text(json.dumps(plan, indent=2), encoding="utf-8"); tmp.replace(d / f"{plan['plan_id']}.json")

def _repo_files(cwd: str, limit: int = 35) -> list[str]:
    root, found, queue = Path(cwd).resolve(), [], [Path()]
    while queue and len(found) < limit:
        try: entries = sorted((root / (rel := queue.pop(0))).iterdir())
        except OSError: continue
        for p in [e for e in entries if e.name[0] != "." and e.name not in SKIP]:
            if p.is_dir(): queue.append(rel / p.name)
            elif p.is_file(): found.append((rel / p.name).as_posix())
    return found[:limit]

def _node(item: dict, i: int, runtime: bool = False) -> dict:
    n = {"id": f"n{i + 1}", "title": str(item.get("title") or f"subtask {i + 1}")[:120],
         "tier": "fast" if str(item.get("tier", "")).lower() == "fast" else "reasoning", "verify_cmd": str(item.get("verify_cmd") or ""),
         "task_spec": str(item.get("task_spec") or item.get("title") or ""), "target_files": [str(f) for f in item.get("target_files") or [] if isinstance(f, (str, Path))],
         "depends_on": [str(d) for d in item.get("depends_on") or [] if isinstance(d, str)]}
    if runtime: n.update(slot=SLOTS[i % 3], task_id=uuid.uuid4().hex[:8], status="pending", attempts=0, result=None)
    return n

def _parse_nodes(text: str) -> list[dict]:
    raw = re.sub(r"```[a-zA-Z]*", "", text).strip(); m = re.search(r"\[.*\]", raw, re.S)
    data = json.loads(m.group(0) if m else raw); nodes = [_node(x, i) for i, x in enumerate(data if isinstance(data, list) else []) if i < 4 and isinstance(x, dict)]
    for n in nodes: n["depends_on"] = [d for d in n["depends_on"] if d in {m["id"] for m in nodes} and d != n["id"]]
    return nodes if len(nodes) >= 2 else []

def decompose_prompt(vague_prompt: str, cwd: str) -> list[dict]:
    """Ask the reasoning model to split vague_prompt into 2-4 scoped DAG subtasks."""
    fb = [_node({"title": vague_prompt[:80] or "task", "tier": "reasoning", "task_spec": vague_prompt}, 0)]
    try:
        cfg = runner.load_config(); binary = shutil.which(cfg.get("opencode_bin", "opencode") or "opencode"); model = cfg.get("tiers", {}).get("reasoning", "")
        if not binary or not model: return fb
        cmd = [binary, "run", "-m", model, "--archived"]
        if url := str(cfg.get("attach_url") or "").strip(): cmd.extend(["--server", url])
        proc = subprocess.run(cmd, cwd=cwd, input=PROMPT_TMPL.format(files="\n".join(_repo_files(cwd)) or "(empty workspace)",
                         prompt=vague_prompt), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90)
        return _parse_nodes(proc.stdout or "") or fb
    except Exception: return fb

def _worker(cwd: str, n: dict) -> dict:
    try: return runner.run_worker(n.get("task_spec", ""), cwd, n.get("tier", "fast"), n.get("target_files") or None, n.get("verify_cmd", ""), task_id=n["task_id"])
    except Exception as exc: return {"task_id": n.get("task_id"), "status": "error", "error": str(exc)}

def _run_waves(cwd: str, plan_id: str, vague_prompt: str = "") -> None:
    plan = _load(cwd, plan_id)
    if not plan: return
    if vague_prompt and plan.get("status") == "planning":
        plan["nodes"] = [_node(n, i, runtime=True) for i, n in enumerate(decompose_prompt(vague_prompt, cwd))]
    nodes, plan["status"] = plan["nodes"], "running"; _save(cwd, plan)
    with ThreadPoolExecutor(max_workers=max(1, int(plan.get("max_parallel") or 3))) as pool:
        while True:
            st = {n["id"]: n.get("status") for n in nodes}
            for n in [n for n in nodes if n.get("status") == "pending" and any(st.get(d) in FAILED for d in n.get("depends_on") or [])]:
                n.update(status="blocked", result={"status": "blocked"})
            ready = [n for n in nodes if n.get("status") == "pending" and all(st.get(d) == "pass" for d in n.get("depends_on") or [])]
            for n in ready: n["status"] = "running"
            _save(cwd, plan)
            if not ready: break
            for fut in as_completed(futures := {pool.submit(_worker, cwd, n): n for n in ready}):
                res = fut.result(); futures[fut].update(status="pass" if res.get("status") == "pass" else "fail", result=res); _save(cwd, plan)
    for n in [n for n in nodes if n.get("status") in ("pending", "running")]: n.update(status="blocked", result={"status": "blocked"})
    plan["status"] = "pass" if nodes and all(n.get("status") == "pass" for n in nodes) else "fail"; _save(cwd, plan)

def submit_plan(cwd: str, nodes: list[dict] | None = None, vague_prompt: str = "", max_parallel: int = 3) -> dict:
    """Create a plan, persist it, and run decompose (if needed) plus DAG waves in a daemon thread."""
    plan_id, root = uuid.uuid4().hex[:8], str(Path(cwd).resolve())
    plan = {"plan_id": plan_id, "cwd": root, "prompt": vague_prompt, "max_parallel": max_parallel, "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "nodes": [_node(n, i, runtime=True) for i, n in enumerate(nodes or [])], "status": "planning" if vague_prompt and not nodes else "running"}
    _save(root, plan)
    threading.Thread(target=_run_waves, args=(root, plan_id, vague_prompt), daemon=True).start()
    return plan

def list_plans(cwd: str) -> list[dict]:
    """List saved plans, newest first by created_at."""
    plans = [p for p in (_load(cwd, f.stem) for f in sorted(_plans_dir(cwd).glob("*.json"))) if p]
    return sorted(plans, key=lambda p: p.get("created_at") or "", reverse=True)

def get_plan(cwd: str, plan_id: str) -> dict | None:
    """Load a plan and attach the live worker log tail to every node."""
    plan, root = _load(cwd, plan_id), str(Path(cwd).resolve())
    for n in (plan or {}).get("nodes") or []: n["log_tail"] = runner.read_task_log(root, n["task_id"], tail_lines=80) if n.get("task_id") else ""
    return plan

def retry_node(cwd: str, plan_id: str, node_id: str, tier: str = "reasoning", instruction: str = "") -> dict | None:
    """Requeue a node with a fresh task_id, unblock downstream nodes, and relaunch the wave runner."""
    plan, root = _load(cwd, plan_id), str(Path(cwd).resolve()); nodes = (plan or {}).get("nodes") or []
    if not (target := next((n for n in nodes if n.get("id") == node_id), None)): return None
    extra = f"Retry instruction: {instruction.strip()}" if instruction.strip() else ""
    if target.get("task_id"): extra = f"{extra}\nPrevious failure tail:\n{runner.read_task_log(root, target['task_id'], tail_lines=40)}".strip()
    target.update(task_id=uuid.uuid4().hex[:8], tier=tier, status="pending", attempts=int(target.get("attempts") or 0) + 1, result=None)
    if extra: target["task_spec"] = f"{target.get('task_spec', '')}\n\n{extra}".strip()
    frontier, downstream = {node_id}, set()
    while frontier: frontier = {n["id"] for n in nodes if set(n.get("depends_on") or []) & frontier} - (downstream := downstream | frontier)
    for n in [n for n in nodes if n.get("id") in downstream and n.get("status") == "blocked"]: n.update(status="pending", result=None)
    plan.update(status="running"); _save(cwd, plan)
    threading.Thread(target=_run_waves, args=(root, plan_id), daemon=True).start()
    return plan

"""Plan engine: decompose prompts into DAG subtasks and execute dependency waves."""

import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import logging
from pathlib import Path
import re
import shlex
import threading
import time
import uuid
from typing import Any, Callable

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
    def _failed_roots(node: dict, node_map: dict[str, dict]) -> list[str]:
        seen_b: set[str] = set()
        roots: list[str] = []
        stack = list(node.get("depends_on") or [])
        while stack:
            did = stack.pop(0)
            if did in seen_b:
                continue
            seen_b.add(did)
            dn = node_map.get(did)
            if not dn or dn.get("status") in (None, "pass"):
                continue
            up_blocked = [x for x in ((dn.get("result") or {}).get("blocked_by") or []) if x]
            if dn.get("status") == "blocked" and up_blocked:
                stack.extend(up_blocked)
            elif did not in roots:
                roots.append(did)
        return roots or [d for d in (node.get("depends_on") or []) if node_map.get(d, {}).get("status") not in (None, "pass")]

    by_id = {n["id"]: n for n in nodes if n.get("id")}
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
                    roots = _failed_roots(n, by_id)
                    n["status"] = "blocked"
                    n["result"] = {
                        "status": "blocked",
                        "blocked_by": roots,
                        "error": f"depends on {', '.join(roots)}" if roots else "Blocked because an upstream dependency did not pass.",
                    }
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
            st = "stopped" if (cancel_event and cancel_event.is_set()) else "blocked"
            res_obj: dict[str, Any] = {"status": st}
            if st == "blocked":
                roots = _failed_roots(n, by_id)
                if roots:
                    res_obj["blocked_by"] = roots
                    res_obj["error"] = f"depends on {', '.join(roots)}"
            n["status"] = st
            n["result"] = res_obj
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


_SUITE_RE = re.compile(
    r"^(?:(?:[^\s]*python(?:3?(?:\.\d+)?)?(?:\.exe)?)\s+-m\s+(?:unittest(?:\s+discover)?|pytest|compileall)|pytest(?:\s+-|\s+tests?(?:[/\\])?$|\s*$)|(?:npm|pnpm|yarn)\s+(?:run\s+)?test\b|cargo\s+test\b|go\s+test\b|dotnet\s+test\b|tsc\b)",
    re.I,
)
_PY_IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+([A-Za-z_][\w.]*)", re.M)
_FILE_TOK_RE = re.compile(r"[\w./\\-]+\.[A-Za-z0-9]{1,8}")


def _norm_rel(path: str) -> str:
    txt = str(path or "").strip().replace("\\", "/")
    while txt.startswith("./"):
        txt = txt[2:]
    return txt.strip("/")


def topo_order_items(items: list[dict]) -> list[dict]:
    """Return items ordered so upstream depends_on entries precede dependents (preserves input ties)."""
    by_id: dict[str, tuple[int, dict]] = {}
    order: list[str] = []
    for idx, it in enumerate(items):
        iid = str(it.get("id") or it.get("agent_id") or f"__{idx}")
        if iid not in by_id:
            by_id[iid] = (idx, it)
            order.append(iid)
    visiting: set[str] = set()
    visited: set[str] = set()
    out: list[dict] = []

    def _visit(iid: str) -> None:
        if iid in visited or iid in visiting or iid not in by_id:
            return
        visiting.add(iid)
        _, item = by_id[iid]
        for dep in item.get("depends_on") or []:
            dkey = str(dep or "").strip()
            if dkey in by_id and dkey != iid:
                _visit(dkey)
        visiting.discard(iid)
        visited.add(iid)
        out.append(item)

    for iid in order:
        _visit(iid)
    return out


def _scan_python_imports(path: Path) -> set[str]:
    mods: set[str] = set()
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return mods
    try:
        tree = ast.parse(src, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    mods.add(alias.name)
                    mods.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module)
                mods.add(node.module.split(".", 1)[0])
        return mods
    except SyntaxError:
        for m in _PY_IMPORT_RE.finditer(src):
            mod = m.group(1)
            mods.add(mod)
            mods.add(mod.split(".", 1)[0])
        return mods


def _imports_from_inline_code(code: str) -> set[str]:
    mods: set[str] = set()
    for m in _PY_IMPORT_RE.finditer(code or ""):
        mod = m.group(1)
        mods.add(mod)
        mods.add(mod.split(".", 1)[0])
    try:
        tree = ast.parse(code or "")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    mods.add(a.name)
                    mods.add(a.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module)
                mods.add(node.module.split(".", 1)[0])
    except SyntaxError:
        pass
    return mods


def _py_mod_names_for_path(rel: str) -> set[str]:
    nr = _norm_rel(rel)
    if not nr.endswith(".py"):
        return set()
    stem_path = nr[:-3]
    parts = [p for p in stem_path.split("/") if p]
    if not parts:
        return set()
    names = {".".join(parts), parts[-1]}
    if parts[-1] == "__init__" and len(parts) > 1:
        names.add(".".join(parts[:-1]))
        names.add(parts[-2])
    return names


def _tokens_for_cmd(cmd: str) -> list[str]:
    try:
        toks = shlex.split(cmd, posix=False)
    except ValueError:
        toks = cmd.split()
    out: list[str] = []
    for t in toks:
        s = t.strip().strip("\"'")
        if s:
            out.append(s)
    return out


def _cmd_mentions_other_file(cmd: str, own_files: list[str], target_files: list[str], cwd: Path | None = None) -> tuple[list[str], bool]:
    """Return (matched_target_files, is_repo_wide_suite) referenced directly or via Python imports."""
    norm_targets = [_norm_rel(p) for p in target_files if _norm_rel(p)]
    if not cmd.strip():
        return [], False
    matched: list[str] = []
    is_suite = False
    base_counts: dict[str, int] = {}
    for p in norm_targets:
        bn = p.rsplit("/", 1)[-1]
        base_counts[bn] = base_counts.get(bn, 0) + 1

    def _add(p: str) -> None:
        if p and p not in matched:
            matched.append(p)

    root_res = cwd.resolve() if cwd else None
    lines = safety.split_verify_lines(cmd)
    imported_mods: set[str] = set()
    for line in lines:
        if _SUITE_RE.match(line.strip()):
            is_suite = True
        toks = _tokens_for_cmd(line)
        i = 0
        while i < len(toks):
            tok = toks[i]
            if tok == "-c" and i + 1 < len(toks):
                code = toks[i + 1]
                imported_mods.update(_imports_from_inline_code(code))
                for fm in _FILE_TOK_RE.findall(code):
                    nfm = _norm_rel(fm)
                    for tgt in norm_targets:
                        if nfm == tgt or (nfm == tgt.rsplit("/", 1)[-1] and base_counts.get(nfm, 0) == 1):
                            _add(tgt)
                i += 2
                continue
            nt = _norm_rel(tok)
            for tgt in norm_targets:
                if nt == tgt or (nt == tgt.rsplit("/", 1)[-1] and base_counts.get(nt, 0) == 1):
                    _add(tgt)
                elif nt.endswith(".py") and root_res:
                    fp = (root_res / nt).resolve()
                    if fp.is_relative_to(root_res) and fp.is_file():
                        imported_mods.update(_scan_python_imports(fp))
            if root_res and tok == "unittest" and i + 1 < len(toks):
                mod_arg = toks[i + 1].strip()
                if mod_arg and not mod_arg.startswith("-"):
                    cand_rel = mod_arg.replace(".", "/") + ".py"
                    fp = (root_res / cand_rel).resolve()
                    if fp.is_relative_to(root_res) and fp.is_file():
                        imported_mods.update(_scan_python_imports(fp))
            i += 1
        # Check unittest module names like `unittest test_calc` matching target `test_calc.py` or on disk
        if "-m" in toks:
            for t in toks:
                if "." in t and not t.startswith("-"):
                    mod_file = t.replace(".", "/") + ".py"
                    for tgt in norm_targets:
                        if tgt == mod_file or tgt.endswith("/" + mod_file):
                            _add(tgt)

    if root_res and imported_mods:
        pass
    elif root_res and not imported_mods:
        # Also inspect existing own test files when running a suite verify command
        if is_suite:
            for of in own_files:
                nof = _norm_rel(of)
                if nof.endswith(".py"):
                    fp = (root_res / nof).resolve()
                    if fp.is_relative_to(root_res) and fp.is_file():
                        imported_mods.update(_scan_python_imports(fp))

    if imported_mods:
        for tgt in norm_targets:
            if _py_mod_names_for_path(tgt) & imported_mods:
                _add(tgt)

    return matched, is_suite


def is_isolated_verify(
    verify_cmd: str,
    own_files: list[str],
    other_rows: list[dict],
    cwd: str | Path | None = None,
) -> tuple[bool, list[dict]]:
    """Determine if a verify command runs solely against own files vs cross-section files/tests."""
    cmd = str(verify_cmd or "").strip()
    if not cmd:
        return True, []
    root = Path(cwd).resolve() if cwd else None
    refs: list[dict] = []
    any_suite = False
    for other in other_rows:
        oid = str(other.get("agent_id") or other.get("id") or "")
        oname = str(other.get("name") or oid or "other")
        ofiles = [str(f) for f in (other.get("target_files") or other.get("files") or []) if f]
        matched, is_suite = _cmd_mentions_other_file(cmd, own_files, ofiles, cwd=root)
        if is_suite:
            any_suite = True
        if matched:
            refs.append({"dep_id": oid, "dep_name": oname, "files": matched, "reason": "verify references other section files"})
    return (not refs and not any_suite), refs


def detect_plan_verify_dependencies(
    rows: list[dict],
    agents: list[dict] | None = None,
    cwd: str | Path | None = None,
    auto_link: bool = False,
) -> list[dict]:
    """Detect verify/import cross-section dependencies, emit warnings, and optionally populate depends_on."""
    name_map = {str(a.get("id")): str(a.get("name") or a.get("id")) for a in (agents or []) if a.get("id")}
    root = Path(cwd).resolve() if cwd else None
    row_by_id: dict[str, dict] = {}
    for r in rows:
        rid = str(r.get("agent_id") or r.get("id") or "")
        if rid:
            row_by_id[rid] = r

    def _reaches(start: str, goal: str) -> bool:
        seen: set[str] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur == goal:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            rnode = row_by_id.get(cur)
            if rnode:
                stack.extend(str(d) for d in (rnode.get("depends_on") or []) if d)
        return False

    warnings_out: list[dict] = []
    for r in rows:
        rid = str(r.get("agent_id") or r.get("id") or "")
        if not rid:
            continue
        rname = name_map.get(rid) or rid
        vcmd = str(r.get("verify_cmd") or "").strip()
        own_files = [str(f) for f in (r.get("target_files") or []) if f]
        other_rows = [o for o in rows if str(o.get("agent_id") or o.get("id") or "") != rid]
        sub_txt = str(r.get("subtask") or "")
        sub_mods = _imports_from_inline_code(sub_txt)

        for other in other_rows:
            did = str(other.get("agent_id") or other.get("id") or "")
            if not did:
                continue
            dname = name_map.get(did) or did
            ofiles = [_norm_rel(str(f)) for f in (other.get("target_files") or []) if _norm_rel(str(f))]
            if not ofiles:
                continue
            matched, _ = _cmd_mentions_other_file(vcmd, own_files, ofiles, cwd=root)
            edit_refs: list[str] = list(matched)
            for of in ofiles:
                bn = of.rsplit("/", 1)[-1]
                if (of in sub_txt or (bn and re.search(rf"(?<![\w./\\-]){re.escape(bn)}(?![\w.-])", sub_txt))) and of not in edit_refs:
                    edit_refs.append(of)
                elif _py_mod_names_for_path(of) & sub_mods and of not in edit_refs:
                    edit_refs.append(of)

            deps = [str(d) for d in (r.get("depends_on") or []) if d]
            already_dep = _reaches(rid, did)
            if auto_link and edit_refs and not already_dep and not _reaches(did, rid):
                deps.append(did)
                r["depends_on"] = deps
                already_dep = True

            if matched:
                msg = (
                    f"{rname}'s verify runs against files owned by {dname} ({', '.join(matched)}); "
                    + (f"runs after {dname} and re-verifies on integrated result." if already_dep else f"recommend running {rname} after {dname}.")
                )
                warnings_out.append({
                    "agent_id": rid,
                    "agent_name": rname,
                    "dep_id": did,
                    "dep_name": dname,
                    "files": matched,
                    "command": vcmd,
                    "already_dependent": already_dep,
                    "message": msg,
                })
    return warnings_out


def annotate_plan_rows(
    rows: list[dict],
    agents: list[dict] | None = None,
    approved_cmds: list[str] | None = None,
    cwd: str | Path | None = None,
    cfg: dict | None = None,
) -> list[dict]:
    """Annotate plan rows with verify approval status and return cross-section verify warnings."""
    extra = (cfg if cfg is not None else runner.load_config()).get("verify_allowlist")
    for r in rows:
        chk = safety.check_verify_command(str(r.get("verify_cmd") or ""), approved_cmds=approved_cmds, extra_allowlist=extra)
        r["verify_needs_approval"] = bool(chk.get("needs_approval"))
        r["verify_reason"] = chk.get("reason") or ""
    return detect_plan_verify_dependencies(rows, agents=agents, cwd=cwd, auto_link=False)


def collect_dep_inputs(
    agents: list[dict],
    snapshots_by_id: dict[str, dict],
    deps: list[str],
) -> tuple[list[str], list[dict]]:
    """Gather upstream committed branches and fallback snapshots for dependent sandboxes."""
    by_id = {str(a.get("id")): a for a in agents if a.get("id")}
    branches: list[str] = []
    snaps: list[dict] = []
    for did in deps:
        dep_ag = by_id.get(str(did))
        if not dep_ag:
            continue
        br = str(dep_ag.get("branch") or "").strip()
        if br and br not in branches:
            branches.append(br)
        sn = snapshots_by_id.get(str(did))
        if isinstance(sn, dict) and sn:
            snaps.append(dict(sn))
    return branches, snaps

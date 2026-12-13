"""Phase 5c live evaluation harness (ORCH_FAKE unset) comparing optimizer off vs on."""

from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.pop("ORCH_FAKE", None)

import brain_adapter
import fs_utils
import model_config
import optimizer
import runner
import sandbox


def _idle_agents() -> list[dict]:
    return [
        {"id": f"agent-{i}", "slot": i, "index": i, "name": f"Agent {i}", "role": ["Core", "Implementer", "Verifier"][i - 1], "model": "Auto", "status": "idle", "target_files": []}
        for i in range(1, 4)
    ]


def _ctx_items(repo: Path, rels: list[str]) -> list[dict]:
    out = []
    for rel in rels:
        p = fs_utils.resolve_safe_path(repo, rel)
        st = p.stat()
        out.append({"path": rel.replace("\\", "/"), "name": p.name, "kind": "file", "size": int(st.st_size), "approx_tokens": fs_utils.approx_tokens(int(st.st_size))})
    return out


def _check_must_keep(must_keep: list[str], opt_prompt: str, plan_res: dict) -> list[str]:
    hay = (opt_prompt or "") + "\n" + json.dumps(plan_res or {})
    norm = " ".join(hay.lower().split())
    return [m for m in must_keep if " ".join(m.lower().split()) not in norm]


def run_eval() -> Path:
    fixtures_path = ROOT / "tests" / "fixtures" / "optimizer" / "fixtures.json"
    sample_repo = ROOT / "tests" / "fixtures" / "optimizer" / "sample_repo"
    out_dir = ROOT / "docs" / "audit_logs" / "optimizer_eval"
    out_dir.mkdir(parents=True, exist_ok=True)

    fixtures = json.loads(fixtures_path.read_text(encoding="utf-8"))
    adapter = brain_adapter.StandaloneBrainAdapter()
    opt_cfg = model_config.optimizer_config()
    opt_model = model_config.resolve_optimizer_model(opt_cfg.get("model", "auto"))
    brain_model = (runner.load_config().get("tiers") or {}).get("brain") or "opencode/big-pickle"

    work_ws = Path(tempfile.mkdtemp(prefix="orch_eval_ws_"))
    try:
        for item in sample_repo.rglob("*"):
            rel = item.relative_to(sample_repo)
            dst = work_ws / rel
            if item.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, dst)
        subprocess.run(["git", "init"], cwd=work_ws, capture_output=True, text=True)
        subprocess.run(["git", "config", "user.email", "eval@example.com"], cwd=work_ws, capture_output=True, text=True)
        subprocess.run(["git", "config", "user.name", "Eval"], cwd=work_ws, capture_output=True, text=True)
        subprocess.run(["git", "add", "."], cwd=work_ws, capture_output=True, text=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=work_ws, capture_output=True, text=True)

        results: list[dict] = []
        print(f"Live Eval starting: {len(fixtures)} fixtures | opt_model={opt_model} | brain_model={brain_model}")

        for fx in fixtures:
            fid = fx["id"]
            prompt = fx["prompt"]
            ctx = _ctx_items(work_ws, fx.get("attachments") or [])
            agents = _idle_agents()
            orig_tokens = optimizer.estimate_tokens(prompt)
            rec: dict = {"id": fid, "category": fx["category"], "orig_tokens": orig_tokens, "attachments": fx.get("attachments") or []}

            for variant in ("off", "on"):
                eff_mode = "off" if variant == "off" else fx.get("mode_on", "auto")
                t0 = time.time()
                fast = adapter._classify_fast_path(prompt, str(work_ws))
                opt_state = optimizer.empty_optimizer_state(mode=eff_mode)
                t_opt = 0.0
                if eff_mode == "off":
                    opt_state = optimizer._failure_state(prompt, "off", "", "Optimizer skipped: mode off", status="skipped")
                elif fast and (fast.get("kind") == "trivial" or eff_mode != "always"):
                    opt_state = optimizer._failure_state(prompt, eff_mode, "", "Optimizer skipped: fast path", status="skipped")
                else:
                    should_run, skip_reason = optimizer.should_run_optimizer(prompt, ctx, mode=eff_mode)
                    if not should_run:
                        opt_state = optimizer._failure_state(prompt, eff_mode, opt_model, f"Optimizer skipped: {skip_reason}", status="skipped")
                    else:
                        t_opt_s = time.time()
                        opt_state = optimizer.optimize_prompt(prompt, work_ws, context_items=ctx, mode=eff_mode, model=opt_model)
                        t_opt = round(time.time() - t_opt_s, 2)

                planner_input = prompt if eff_mode == "off" else optimizer.build_planner_prompt(opt_state)
                planner_tokens = optimizer.estimate_tokens(planner_input)

                t_plan_s = time.time()
                plan_err = ""
                try:
                    plan_res = adapter.plan_prompt(
                        planner_input,
                        str(work_ws),
                        "split",
                        agents,
                        brain_model,
                        context_items=ctx,
                        optimizer_hints=opt_state.get("hints") if eff_mode != "off" else None,
                    )
                except Exception as exc:
                    plan_err = str(exc)
                    plan_res = {"kind": "error", "message": plan_err, "rows": []}
                t_plan = round(time.time() - t_plan_s, 2)
                total_t = round(time.time() - t0, 2)

                rows = plan_res.get("rows") or []
                missing = _check_must_keep(fx.get("must_keep") or [], planner_input, plan_res)
                forb_hits = [f for f in (fx.get("forbidden") or []) if f in json.dumps(opt_state) or f in json.dumps(plan_res)]
                hints_d = (opt_state.get("hints") or {}) if eff_mode != "off" else {}
                routed_auto = model_config.resolve_auto_model(
                    role="implementer",
                    task_spec=planner_input,
                    index=0,
                    reasoning_depth=str(hints_d.get("reasoning_depth") or ""),
                    suggested_sections=int(hints_d.get("suggested_sections") or 0),
                )

                rec[variant] = {
                    "mode_used": eff_mode,
                    "opt_status": opt_state.get("status"),
                    "opt_reason": opt_state.get("reason", ""),
                    "complexity": opt_state.get("complexity", ""),
                    "routed_auto_model": routed_auto,
                    "questions_count": len(opt_state.get("questions") or []),
                    "questions": opt_state.get("questions") or [],
                    "planner_input_tokens": planner_tokens,
                    "opt_sec": t_opt,
                    "plan_sec": t_plan,
                    "total_sec": total_t,
                    "plan_kind": plan_res.get("kind"),
                    "plan_engine": plan_res.get("engine", ""),
                    "sections": len(rows),
                    "agents_assigned": [r.get("agent_id") for r in rows],
                    "verify_cmds": [r.get("verify_cmd") for r in rows if r.get("verify_cmd")],
                    "plan_rows": [{"title": r.get("title"), "agent_id": r.get("agent_id"), "target_files": r.get("target_files"), "verify_cmd": r.get("verify_cmd")} for r in rows],
                    "missing_must_keep": missing,
                    "forbidden_hits": forb_hits,
                    "plan_error": plan_err or (plan_res.get("message") if plan_res.get("kind") == "clarify" else ""),
                    "planner_input_preview": planner_input[:400],
                }
                print(
                    f"  [{fid}] {variant}: status={rec[variant]['opt_status']} "
                    f"tok={planner_tokens} sections={len(rows)} kind={plan_res.get('kind')} "
                    f"t={total_t}s missing={missing} forb={forb_hits}"
                )

            results.append(rec)

        ts_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        json_out = out_dir / "eval_results.json"
        json_out.write_text(json.dumps({"timestamp": ts_str, "optimizer_model": opt_model, "brain_model": brain_model, "results": results}, indent=2), encoding="utf-8")

        md_lines = [
            f"# Optimizer Live Eval ({ts_str})",
            f"- Optimizer model: `{opt_model}`",
            f"- Planner model: `{brain_model}`",
            "",
            "| Fixture | Orig Tok | On Status | Off Tok | On Tok | Delta Tok | Off Plan (sec/kind) | On Plan (sec/kind) | Missing Keep | Forbidden |",
            "|---|---:|---|---:|---:|---:|---|---|---|---|",
        ]
        tok_saved_cases = 0
        tok_total_off = 0
        tok_total_on = 0
        for r in results:
            off_v = r["off"]
            on_v = r["on"]
            dt = on_v["planner_input_tokens"] - off_v["planner_input_tokens"]
            if on_v["opt_status"] in ("done", "repaired"):
                tok_total_off += off_v["planner_input_tokens"]
                tok_total_on += on_v["planner_input_tokens"]
                if dt < 0:
                    tok_saved_cases += 1
            md_lines.append(
                f"| {r['id']} | {r['orig_tokens']} | {on_v['opt_status']} | {off_v['planner_input_tokens']} | {on_v['planner_input_tokens']} | {dt:+d} | "
                f"{off_v['sections']} ({off_v['plan_kind']}, {off_v['total_sec']}s) | {on_v['sections']} ({on_v['plan_kind']}, {on_v['total_sec']}s) | "
                f"{', '.join(on_v['missing_must_keep']) or '-'} | {', '.join(on_v['forbidden_hits']) or '-'} |"
            )
        md_lines.append("")
        md_lines.append(f"Completed active optimizations token sum: off={tok_total_off} -> on={tok_total_on} (reduced in {tok_saved_cases} active runs).")
        md_out = out_dir / "eval_summary.md"
        md_out.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
        print(f"Saved live eval reports to {out_dir}")
        return out_dir
    finally:
        sandbox._rmtree_win(work_ws)


if __name__ == "__main__":
    run_eval()

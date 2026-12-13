# Prompt Optimizer Design (`Clarify` Stage)

## 1. Exact Pipeline Insertion Point
Current flow (`session_store.py::SessionStore.submit_task` L1167, `_plan_worker` L1196 -> `brain_adapter.py::plan_prompt` L122):
1. `SessionStore.submit_task(prompt, auto_approve=None, tab_id=None, optimize=None)` captures the raw user text, updates `brain.stage = "Clarify"`, emits `user` message + `run.state`, and spawns `_plan_worker`.
2. Inside `_plan_worker` (before `adapter.plan_prompt`):
   - **Step A (Fast path first):** Run `StandaloneBrainAdapter._classify_fast_path(text, cwd)`. Trivial greetings (`hi`, `hello`, etc.) return immediately without calling the optimizer or planner.
   - **Step B (Optimizer gate & run):** Evaluate `optimize` override or persisted `state.brain.optimizer_mode` (`off | auto | always`) against `optimizer.should_run_optimizer(...)`.
     - If skipped/disabled/failed/rejected/passthrough: set `brain.optimizer` status cleanly (`skipped`, `failed`, `rejected`, `passthrough`), keep the original prompt verbatim, emit `optimizer.done`, and proceed straight to `adapter.plan_prompt`.
     - If running (`optimizer.started`, `review_status = "Optimizing..."`, cancelable via `self._global_cancel`): invoke `optimizer.optimize_prompt(...)` -> run Phase 2 Fidelity Guard (`verify_fidelity`) -> emit `optimizer.done` + redacted `"Optimizer (model X)"` summary in Brain state.
   - **Step C (One-round blocking questions):** If `blocking_questions` is non-empty (max 3), pause at `stage = "Clarify"` (`run_state = "Clarifying"`) showing one-click chips + `"Proceed with assumptions"`. Resuming via `answer_optimizer_questions()` / `replan_from_optimizer()` skips Step B (never calls the optimizer a second time!) and invokes `adapter.plan_prompt` directly.
   - **Step D (Planner handoff):** Pass `effective_prompt` (`optimized_prompt` + appended `Verbatim details:` if repaired + `Acceptance criteria:` + target hints, OR original prompt on skip/passthrough/reject) to `adapter.plan_prompt(..., optimizer_result=opt)`. `validation` criteria flow into `comp_engine.build_comp_report(...)` (`comp_report.acceptance_criteria`) and `BrainAdapter.review(...)`.

*CLI (`cli.py`) and MCP server (`server.py`) contracts are completely unchanged.*

## 2. State Fields & Persistence (`.agent-orch/session.json` + `GET /api/state`)
- `state["optimizer_mode"]`: `"auto" | "off" | "always"` (initialized from `config.yaml`, persisted via Settings popover / `/api/brain/config`).
- `state["brain"]["original_prompt"]`: raw prompt always preserved verbatim (redacted).
- `state["brain"]["optimizer"]`:
  ```json
  {
    "status": "skipped|running|done|repaired|rejected|failed|passthrough|idle",
    "reason": "", "model": "", "question_round_used": false,
    "original_tokens": 0, "optimized_tokens": 0, "complexity": "low|medium|high",
    "hints": {"reasoning_depth": "low", "needs_tools_or_research": false, "parallelizable": false, "suggested_sections": 2, "suggested_mode": "split"},
    "objective": "", "constraints": [], "assumptions": [], "unresolved": [],
    "questions": [], "answers": {}, "validation": [], "dropped": [],
    "target_files": [], "verbatim": [], "optimized_prompt": "", "effective_prompt": "", "diff": ""
  }
  ```
- `comp_report["acceptance_criteria"]`: list of up to 8 redacted strings from `brain.optimizer.validation`.

## 3. New SSE Events & HTTP Routes
- **SSE Events** (all payloads passed through `redact.redact_obj` inside `SessionStore._emit`):
  - `optimizer.started`: `{"model": str, "mode": str, "original_tokens": int}`
  - `optimizer.done`: `{"optimizer": <brain.optimizer snapshot>}`
- **HTTP Routes** (`ui_server.py`, localhost-only w/ Host + Origin + `X-Orch-Tab` lock):
  - `POST /api/task`: accepts optional `"optimize"` boolean/mode override; forwards to `submit_task(..., optimize=...)`.
  - `POST /api/brain/config`: accepts optional `"optimizer_mode"` (`off|auto|always`) & `"optimizer_model"`.
  - `POST /api/optimizer/answer`: records question answers or `proceed_with_assumptions: true`, appends `"Clarifications:"`, runs planner once.
  - `POST /api/optimizer/replan`: accepts `use_original: true` or edited `prompt` (valid while agents have not started) and re-plans without re-optimizing.

## 4. `config.yaml` Additions
```yaml
tiers:
  optimizer: google/gemini-3.5-flash-lite
optimizer:
  mode: auto          # off | auto | always
  model: auto         # auto (uses tiers.optimizer + health filter) or explicit provider/model
  timeout_sec: 20
  min_chars: 400
  fidelity_check: true
  max_questions: 3
```

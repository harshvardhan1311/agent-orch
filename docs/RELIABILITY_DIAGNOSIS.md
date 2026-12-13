# Reliability Diagnosis — Workspace `UI` Run (`3121435e` & Predecessor Attempts)

Date: 2026-12-14  
Branch check: `feature/model-failover` does not exist (`feature/reliability` branched from `feature/prompt-optimizer` HEAD `06a861b`; minimal failover primitives — error classifier, per-model cooldown, and chains from `config.yaml` — will be implemented cleanly inside this branch).  
Artifacts inspected (read-only, secret-redacted via `redact.py`):
- `C:\Users\harsh\Downloads\UI\.agent-orch\session.json` (`run_id=3121435e`, `run_state=Error`, `comp_mode=split`)
- `C:\Users\harsh\Downloads\UI\.agent-orch\logs\{351a67f6,d7171a7a,b9847102,42192dd7,4c30ab00}.log`
- `model_config.py`, `brain_adapter.py`, `runner.py`, `comp_engine.py`, `session_store.py`, `ui_static/app.js`

---

## (1) Why Agent 1 Got the Reasoning Model (`*-reasoning`)

- **Observed state:** `plan.rows[0]` (`agent-1`, role `Implementer`) had `model: "Auto"` and `resolved_model: "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"` (`model_used` on `agent-1` in `session.json`).
- **Exact prompt text:** `"C:\\Users\\harsh\\Downloads\\UI look at this file and learn about it make me a parallel ui folder in side the ui folder and me me a ui similar to the idea of this but a compeletly new ui use skills that are present and split the work"`
- **Direct reproduction:** Running `model_config.resolve_auto_model('Implementer', task, 0)` in Python on the exact `active_prompt` returned `'nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning'`.
- **Root cause (`model_config.py:131-137`):** `wants_reason` scans `role_l = f"{role} {task_spec}".lower()` using unanchored raw substring checks (`any(k in role_l for k in (..., "comp", ...))`). The substring `"comp"` matched inside the misspelled word `"compeletly"`, forcing `Agent 1` onto `tiers.reasoning`.
- **Compounding defect (`brain_adapter.py:210, 224`):** The Brain planner JSON schema does not include an explicit per-section `tier` field (`"fast"|"reasoning"`), leaving every `"Auto"` row reliant on substring heuristics over raw/subtask text.

---

## (2) Was the Plan the Local Fallback, and Which Error Caused It?

- **YES — local fallback plan was used.**
- **Evidence in `session.json` (`messages[id=5acf47df]`, `ts="23:54:19"`, `engine="local fallback"`):**  
  `"Planned 2 agent section(s) (local planner fallback after error: opencode run timed out after 45s)."`
- **Root cause (`brain_adapter.py:213, 246-271`):** `StandaloneBrainAdapter.plan_prompt()` called `runner.run_prompt(spec_prompt, ..., model=brain_model, timeout=45)` against configured `tiers.brain` (`nvidia/nvidia/nemotron-3.5-lightning-30b-a3b`), which timed out at **45s** (with no Brain model failover chain). It caught `Exception` into `note` and built the static 2-section fallback template (`brain_adapter.py:250-270`):
  - Row 0: `"Core Implementation"` / role `"Implementer"`, `subtask` = raw prompt + `"\nFocus on the primary implementation file(s)."`
  - Row 1: `"Validation & Tests"` / role `"Verifier"`, `verify_cmd = '"...\\python.exe" -m compileall -q .'` (even though `UI` is an HTML/CSS/JS workspace with no Python tests!).

---

## (3) How Long Agent 1 Was Actually Active vs Idle Before Timeout

- **Observed logs & state:**
  - `session.json` records `agent-1`: `status="timeout"`, `task_id="42192dd7"`, `duration_sec=181.36`, `log_count=437`, ending inJS DOM snippet lines + `> build · nvidia/nemotron-3-nano-omni-30b-a3b-reasoning` + `TIMEOUT`.
  - Disk log inspection revealed **two overlapping `agent-1` executions** ran seconds apart:
    - `d7171a7a.log`: `00:00:36 -> 00:03:36` (`180.57s`, `206` lines) — actively emitting tool/code lines (`> build`, JS panel selectors) right up until killed by the **180s hard timeout** (`runner.py:491, 572-579`, `\nTIMEOUT\n`).
    - `42192dd7.log`: `00:00:48 -> 00:03:23` (`155.18s`, `232` lines) — actually completed cleanly with `"The task has been completed successfully..."` in `ui-minimalist/`.
  - `206 + 232` lines streamed concurrently into `agent-1["logs"]` (`437` lines after filtering/splitting), and `d7171a7a` / `42192dd7` state updates overwrote `agent-1` in `timeout` state.
- **Active vs idle duration:** `runner.py:506` does not record per-line timestamps, so exact seconds of intra-stream pauses are **UNVERIFIED** from disk logs alone; however, log tails and file `ctime`/`mtime` confirm `d7171a7a.log` was actively producing output within its final step up to the **180s hard cap** (and an `idle_timeout_sec` inactivity check does not exist yet in `runner.py`).

---

## (4) Why Agent 2 Took 39s to Fail and Whether the Fast Rate-Limit Abort Fired

- **Did `_FATAL_OUTPUT_RE` fire? YES.** Both `b9847102.log` (`00:00:41 -> 00:01:20`, **38.91s**, 23 lines) and `4c30ab00.log` (`00:00:50 -> 00:01:12`, **22.04s**, 15 lines) contain:  
  `ABORTED: [stderr] ! retrying (attempt 2): Rate limit exceeded for model gemini-3.5-flash-lite (limit: 15 requests per minute on Free Tier). Please retry in 41s [48s in 4c30ab00]...`  
  Matches `_FATAL_OUTPUT_RE` (`runner.py:35-38, 507-508`: `r"(rate limit exceeded|...|please retry in \d+[hm])"`). Note `retry in 41s` was matched by `"rate limit exceeded"`!
- **Why it still took 39s:** OpenCode CLI (`opencode run`) executed **~8 multi-turn tool calls** (`Glob *UI*`, `Glob *`, 4x `Read`, 2x `Write index.html` and `Write css/styles.css`) over ~38s before hitting Gemini Free Tier's `15 requests per minute` ceiling on turn 9. Once OpenCode printed `! retrying (attempt 2): Rate limit exceeded ...`, `_FATAL_OUTPUT_RE` killed OpenCode immediately rather than letting OpenCode sleep 41s–48s.
- **UI/Card defects:**
  - `runner.py:589` skips `verify_cmd` when `status != "pass"` (`verify_exit_code = None`), so the UI rendered `"Verify: not run"` instead of `"Verify: skipped (agent failed)"`.
  - No countdown / `"Switch model now"` action or auto-retry exists on the card (`Verify` / `FAIL` only).

---

## (5) Why the Brain Review Treated Infrastructure Failures as Verification Failures

1. **`comp_engine._build_split_result()` (`comp_engine.py:505-523, 886-901`):** Sets `v_ok = (st == "pass") and (v_code in (None, 0))` unconditionally, collapsing `status="timeout"` and `status="fail"` (rate-limit abort) into `"verify_passed": False`.
2. **`comp_engine.build_comp_report()` (`comp_engine.py:895-896, 912-926`):** Adds `f"{r['name']} failed verification"` to `comp_report["risks"]` for EVERY row with `verify_passed == False`, and emits **no `failure_kind`**, **no `attempts`**, and **no `partial_files`** fields in `comp_report`.
3. **`StandaloneBrainAdapter.review()` (`brain_adapter.py:385-391`):** The review prompt gives the Brain model zero instructions to differentiate `rate_limit` / `timeout` infrastructure failures from code/test verification failures — so `nvidia/nvidia/nemotron-3.5-lightning-30b-a3b` accurately read `verify_passed: false` and `risks` and concluded `"both failed verification"`.

---

## (6) Why Two `comp_report` Cards and Two Brain Reviews Stacked

- **Evidence in `UI/.agent-orch/session.json` `brain.messages`:**
  - Burst 1: `68af7c18` (`00:01:24`, `comp_report`), `eb8b0a74` (`00:01:41`, `comp_report`), `216be0cd` (`00:01:50`, Brain review), `5ebe33ec` (`00:02:07`, Brain review).
  - Burst 2: `efd7f6e6` (`00:04:13`, `comp_report`), `a47d6a9e` (`00:04:27`, `comp_report`), `ba93c5cc` (`00:04:45`, Brain review), `c4c41eec` (`00:04:59`, Brain review).
- **Root causes in `session_store.py`:**
  1. **No run-in-progress guard or single-flight execution on `approve_plan()` (`L1661-1760`) and `retry_agent()` (`L2259-2297`):** Double-clicking **Approve & run**, clicking per-card **Run** / **Retry** while a run or sibling agent is active, or overlapping calls spawn concurrent `_execute_agents` daemon threads (`d7171a7a`/`b9847102` at `00:00:36-41` and `42192dd7`/`4c30ab00` at `00:00:48-50` overlapped by 12s).
  2. **Unconditional `_finish_pipeline()` (`session_store.py:1984, 2080-2132`):** Every `_execute_agents` thread (whether full DAG or single-agent retry) ends by running `_finish_pipeline()` -> `_add_message("brain", ..., kind="comp_report")` -> `_run_brain_review_sequence()` -> `_add_message("brain", reaction_txt)`. Thus 2 overlapping threads emitted 2 `comp_report` cards (`00:04:13`, `00:04:27`) and 2 Brain review replies (`00:04:45`, `00:04:59`) into `brain.messages`.
  3. **Stepper green `Final` defect (`session_store.py:2137-2141`, `ui_static/app.js:835-839`):** `_run_brain_review_sequence()` sets `brain.stage = "Final"` and `review_status = "Final ready"` unconditionally even when `overall == "FAIL"` and `run_state = "Error"`, and UI renders step `"Final"` active/green rather than an amber `"Finished with issues"` state.

---

## (7) Whether the `RETRY_AGENT` Parser Accepts a Line Wrapped in `**` or Backticks

- **Exact line in `UI/.agent-orch/session.json` (`output.final_text`):**  
  `**RETRY_AGENT: agent-1 | Failed verification; reasoning model better suited to interpret UI design task, create parallel ui folder, and implement a completely new UI using available skills.**`
- **Current regex (`brain_adapter.py:409`):** `re.search(r"RETRY_AGENT:\s*([^\s|]+)\s*\|\s*(.+)", reply)`
- **Tested behavior on `**` and backtick variants:**
  - `'**RETRY_AGENT: agent-1 | reason**'` -> matches `agent_id='agent-1'`, **corrupts `reason` with trailing `'reason**'`** (`'using available skills.**'`).
  - `` '`RETRY_AGENT: agent-1 | reason`' `` -> corrupts `reason` with trailing ``'`'``.
  - `'RETRY_AGENT: **agent-1** | reason'` -> captures `'**agent-1**'` as `cand_id`, fails `cand_id in valid_ids`, and **silently ignores the retry** as unknown agent!
  - `` 'RETRY_AGENT: `agent-1` | reason' `` -> captures ``'`agent-1`'``, fails `cand_id in valid_ids`, and **silently ignores the retry**!
  - `'**RETRY_AGENT**: agent-1 | reason'` -> returns **`None`** (`**` sits between `RETRY_AGENT` and `:`).
  - `'- retry_agent: agent-1 | reason'` -> returns **`None`** (missing `re.IGNORECASE`).

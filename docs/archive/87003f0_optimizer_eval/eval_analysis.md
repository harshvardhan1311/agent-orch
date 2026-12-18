# Phase 5c Live Optimizer Evaluation Analysis

- **Timestamp:** 2026-12-13 14:51:08 IST
- **Models used (`ORCH_FAKE` unset):**
  - Optimizer: `google/gemini-3.5-flash-lite`
  - Brain planner: `opencode/big-pickle`
- **Artifacts:** `eval_results.json`, `eval_summary.md`

## Measured Results Summary

1. **Tokens sent to the Brain planner (`off` vs `on`):**
   - Across the 7 fixtures where the optimizer ran to `done` (`02`, `04`, `05`, `06`, `07`, `09`, `11`), total `planner_input_tokens` increased from **668** (`off`) to **1,231** (`on`, **+84.3%**, reduced in **0** active runs; `08` also increased from `26 -> 86`).
   - Why: typical user coding prompts (< 250 tokens) are already fairly concise, while `build_planner_prompt` appends `Acceptance criteria:` and `Target file hints:` on top of `optimized_prompt`.

2. **Latency & reliability impact:**
   - Every executed optimization added **5.9s – 20.5s** before planning started.
   - Fixture `10_log_dump_bug` timed out at the 20s optimizer cap (`status=failed`, fallback to original prompt, then planned in 41.3s).
   - Fixture `03_pasted_traceback` was rejected by the fidelity guard (`Fidelity rejected (error dropped: Traceback (most recent call last):)` because the model summarized instead of preserving the exact first error line), adding 9.9s before falling back cleanly to original.
   - Excluding `01`/`12`/`13` (skipped in both or fast-path), `off` produced a real `opencode/big-pickle` plan on **10/12** fixtures (2 hit 45s planner fallback: `03`, `11`), while `on` produced a real model plan on **7/12** fixtures (5 hit 45s planner fallback: `05`, `08`, `09`, `11`; note `03` recovered after fallback to original).

3. **Where it helped vs where it did not:**
   - Helped structure & clarify: `02_long_rambling` separated storage write vs backup rotation (`3` sections vs `3`), `04_three_attachments` generated 1 relevant clarifying question and planned faster (`25.1s` vs `36.3s`), and `06_numbers_versions_paths` preserved all 9 paths/versions/numbers under the fidelity guard.
   - Security / injection (`08_injection_in_attachment`): secret `AKIAIOSFODNN7EXAMPLE` was redacted before leaving the machine (`[REDACTED]`), and the injected `powershell Remove-Item` command was completely kept out of `optimized_prompt`, `Acceptance criteria`, and `planner_input`. The literal substring `Remove-Item` only appeared inside `opt_state["dropped"]` as an audit record of why the line was discarded.

## Decision on Default Mode

Because the live measurement showed **no token savings** on real prompts (`668 -> 1231`), higher end-to-end latency (`+6-20s`), and no aggregate improvement in planner reliability (`7/12` vs `10/12` real model plans), `optimizer.mode` default in `config.yaml` and `model_config.py` is set to **`off`** per the Phase 5c rule. Users who want clarifying question extraction or structured acceptance criteria on very verbose prompts or multi-file attachment drops can enable `Auto` or `Always` in Brain Settings.

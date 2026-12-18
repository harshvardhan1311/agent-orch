# Prompt Optimizer Decision Record (`Keep (off by default)` vs `Remove`)

Source evidence: `docs/archive/87003f0_optimizer_eval/eval_summary.md`, `docs/archive/87003f0_optimizer_eval/eval_analysis.md`, `docs/archive/87003f0_optimizer_eval/eval_results.json` (13 fixtures, Optimizer `google/gemini-3.5-flash-lite`, Brain planner `opencode/big-pickle`).

## Measured Numbers (`off` vs `on`)

| Metric | Optimizer `off` | Optimizer `on` (`auto`/`always`) | Delta / Observation |
|---|---:|---:|---|
| Completed active prompt planner tokens (`02,04,05,06,07,09,11`) | `668` | `1,231` | **`+84.3%`** (`+563` tokens; reduced in `0` active runs) |
| Added pre-plan latency | `0s` | `+5.9s` to `+20.5s` per executed call | `10_log_dump_bug` hit `20s` optimizer timeout fallback |
| Real Brain model plans produced (non-skipped `12` prompts) | `10 / 12` | `7 / 12` | Increased Brain planner timeouts (`45s` fallback) when enabled |
| Fidelity & safety (`03`, `06`, `08`) | Pass-through to planner | `03` rejected truncated traceback (`0` lost info); `06` kept `9/9` paths/versions/nums; `08` redacted `AKIA...` and dropped `Remove-Item` | Fidelity guard & prompt injection isolation worked cleanly |
| Clarifying questions (`04_three_attachments`) | `0` | `1` structured clarifying question; planner time dropped `36.3s -> 25.1s` | Useful when attachments are dropped onto an ambiguous prompt |

## Comparison

1. **Option A — Keep (`mode: off` by default) [RECOMMENDED]:**
   - Preserves `0` latency / `0` token penalty by default (`mode: off` in `config.yaml`).
   - Retains clarifying questions, structured acceptance criteria (`comp_report.acceptance_criteria`), and injection-isolated attachment summaries for users who opt into `Auto` or `Always` in Settings on multi-attachment or rambling requests.
   - Code cost: `optimizer.py` is `873` lines (`< 1,200`), decoupled behind `optimize_prompt()` and clean unit/E2E tests.
2. **Option B — Remove completely:**
   - Removes ~873 lines (`optimizer.py`), Clarify question UI, and `optimizer` config/settings keys (~15% less UI/pipeline surface).
   - Loses structured acceptance-criteria checks and opt-in clarifying question flows on messy multi-file tasks without helping runtime speed (since `off` already short-circuits in `0s`).

## Recommendation & Gate

- **Recommendation:** **Keep** with `optimizer.mode: 'off'` default (and revisit removal only if no user workflow enables `Auto`/`Always`).
- **Action taken:** No optimizer code has been deleted; waiting on maintainer decision before any removal.

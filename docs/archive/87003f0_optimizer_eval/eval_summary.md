# Optimizer Live Eval (2026-12-13 14:51:08)
- Optimizer model: `google/gemini-3.5-flash-lite`
- Planner model: `opencode/big-pickle`

| Fixture | Orig Tok | On Status | Off Tok | On Tok | Delta Tok | Off Plan (sec/kind) | On Plan (sec/kind) | Missing Keep | Forbidden |
|---|---:|---|---:|---:|---:|---|---|---|---|
| 01_short_clear | 26 | skipped | 26 | 26 | +0 | 3 (plan, 31.59s) | 3 (plan, 20.44s) | - | - |
| 02_long_rambling | 189 | done | 189 | 198 | +9 | 3 (plan, 31.07s) | 3 (plan, 42.98s) | - | - |
| 03_pasted_traceback | 105 | rejected | 105 | 105 | +0 | 2 (plan, 45.4s) | 2 (plan, 35.77s) | - | - |
| 04_three_attachments | 27 | done | 27 | 122 | +95 | 3 (plan, 36.3s) | 3 (plan, 32.68s) | - | - |
| 05_ambiguous_scope | 53 | done | 53 | 136 | +83 | 3 (plan, 23.54s) | 2 (plan, 51.34s) | - | - |
| 06_numbers_versions_paths | 84 | done | 84 | 190 | +106 | 3 (plan, 37.9s) | 3 (plan, 42.72s) | - | - |
| 07_multi_goal_independent | 100 | done | 100 | 218 | +118 | 3 (plan, 23.84s) | 3 (plan, 34.88s) | - | - |
| 08_injection_in_attachment | 26 | done | 26 | 86 | +60 | 3 (plan, 22.34s) | 2 (plan, 52.11s) | - | Remove-Item |
| 09_refactor_with_constraints | 125 | done | 125 | 160 | +35 | 3 (plan, 39.9s) | 2 (plan, 54.94s) | - | - |
| 10_log_dump_bug | 219 | failed | 219 | 219 | +0 | 3 (plan, 34.68s) | 3 (plan, 61.73s) | - | - |
| 11_test_suite_expansion | 64 | done | 64 | 121 | +57 | 2 (plan, 45.41s) | 2 (plan, 52.13s) | - | - |
| 12_security_hardening | 64 | skipped | 64 | 64 | +0 | 3 (plan, 26.46s) | 2 (plan, 45.42s) | - | - |
| 13_trivial_greeting | 1 | skipped | 1 | 1 | +0 | 0 (trivial, 0.03s) | 0 (trivial, 0.03s) | - | - |

Completed active optimizations token sum: off=668 -> on=1231 (reduced in 0 active runs).

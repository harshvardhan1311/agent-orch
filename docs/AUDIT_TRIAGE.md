# Hardening Pass — Baseline Metrics & Audit Triage

- **Baseline tag:** `pre-hardening` -> `565f981` (`fix/needs-attention-run-state`)
- **Hardening branch:** `chore/hardening-pass`
- **Local config commit (A1):** `f20198b` (`config: local model settings` — restored `# Default off per Phase 5c live eval (planner tokens rose 668->1231 on active runs, +6-20s latency)` in `config.yaml`)
- **Runtime versions:** `Python 3.12.10`, `git version 2.50.1.windows.1`, `opencode v2.5.0`, Windows (`win32`)
- **Git objects (`git count-objects -vH`):** `count: 540`, `size: 23.37 MiB`, `in-pack: 0`, `packs: 0`, `size-pack: 0 bytes`, `prune-packable: 0`, `garbage: 0`, `size-garbage: 0 bytes`

---

## Baseline Test Suite (`ORCH_FAKE=1`, `--durations=25`)

Command: `$env:ORCH_FAKE='1'; .\.venv\Scripts\python.exe -m pytest -q --durations=25`  
Result: **`1 failed, 68 passed, 23 subtests passed in 273.07s (0:04:33)`**  
Failure: `tests/test_reliability_phase2.py::FailoverUnitTests::test_run_prompt_failover_across_brain_and_optimizer` (`AssertionError: 'Core Implementation' != 'Edit app.py'`).

### Slowest 25 Durations
| Duration | Phase | Test |
|---|---|---|
| `20.42s` | call | `tests/test_ui_clicks.py::UIClickTests::test_reliability_phase5_clicks_and_xss` |
| `18.22s` | call | `tests/test_reliability_phase2.py::Phase2TimeoutAndPartialTests::test_timeout_validation_and_partial_work_capture_resume` |
| `17.19s` | call | `tests/test_e2e_orch.py::AgentOrchE2ETests::test_09_overlap_fixes_rename_scope_auto_retry_and_ask_brain` |
| `11.72s` | call | `tests/test_e2e_orch.py::AgentOrchE2ETests::test_08_brain_link_fallback_handoff_failure_and_resend` |
| `11.56s` | call | `tests/test_reliability_phase2.py::Phase2TimeoutAndPartialTests::test_resume_partial_never_and_auto_policies` |
| `10.87s` | call | `tests/test_reliability_phase4.py::Phase4ReviewAndPlannerTests::test_4c_planner_fallback_honesty_never_auto_approves_and_retry_planning` |
| `10.69s` | call | `tests/test_e2e_orch.py::AgentOrchE2ETests::test_02_split_overlapping_edits_conflict_resolve_verify_final` |
| `10.52s` | call | `tests/test_phase3_correctness.py::Phase3CorrectnessTests::test_3a_three_agent_split_conflict_never_silently_merged_and_manual_resolve` |
| `10.46s` | call | `tests/test_e2e_orch.py::AgentOrchE2ETests::test_01_split_happy_path_through_brain_final` |
| `9.87s` | call | `tests/test_reliability_phase4.py::Phase4ReviewAndPlannerTests::test_4d_one_comp_report_and_review_per_attempt_group_and_resend` |
| `8.52s` | call | `tests/test_e2e_orch.py::AgentOrchE2ETests::test_03_race_three_candidates_pick_winner_brain_review_final` |
| `8.47s` | call | `tests/test_e2e_orch.py::AgentOrchE2ETests::test_04_remove_running_agent_kills_cleans_worktree_unassigns_and_undo` |
| `7.31s` | call | `tests/test_optimizer_pipeline.py::OptimizerPipelineE2ETests::test_5a_controllable_failures_injection_and_secret_redaction` |
| `6.62s` | call | `tests/test_phase1_safety.py::Phase1SafetyTests::test_1a_redaction_every_pattern_every_sink` |
| `6.57s` | call | `tests/test_ui_clicks.py::UIClickTests::test_interactive_ui_flows` |
| `5.50s` | call | `tests/test_reliability_phase3.py::Phase3AutoRetryTests::test_wait_then_retry_and_stop_cancels_pending_timer` |
| `5.30s` | call | `tests/test_reliability_phase3.py::Phase3AutoRetryTests::test_rate_limit_switches_model_fresh_sandbox_and_persists_history` |
| `5.29s` | call | `tests/test_optimizer_pipeline.py::OptimizerPipelineE2ETests::test_5b_trivial_fast_path_one_round_questions_tab_lock_and_comp_criteria` |
| `5.28s` | call | `tests/test_reliability_phase3.py::Phase3AutoRetryTests::test_timeout_retries_once_at_1_5x_then_stops_with_suggestions_and_verify_not_retried` |
| `5.23s` | call | `tests/test_ui_clicks.py::UIClickTests::test_optimizer_ui_flows` |
| `4.88s` | call | `tests/test_reliability_phase2.py::Phase2TimeoutAndPartialTests::test_idle_vs_hard_timeout_fake_worker` |
| `4.53s` | call | `tests/test_app_contracts.py::AgentOrchContractTests::test_final_run_state_matches_comp_overall_contract` |
| `4.51s` | call | `tests/test_reliability_phase3.py::Phase3AutoRetryTests::test_race_exclusion_concurrency_cap_single_flight_and_paid_confirm` |
| `4.07s` | call | `tests/test_e2e_orch.py::AgentOrchE2ETests::test_05_project_directory_init_git_context_attach_at_and_drop` |
| `4.00s` | call | `tests/test_phase3_correctness.py::Phase3CorrectnessTests::test_3b_failed_integrated_verify_marks_staged_unverified` |

---

## Audit Findings Triage (`docs/PROJECT_AUDIT_2026-12-19.md`)

| # | Finding | Verdict | Verified Evidence & Analysis |
|---:|---|---|---|
| 1 | Documented test command fails | **Confirmed** | Running `$env:ORCH_FAKE='1'; .\.venv\Scripts\python.exe -m pytest -q` fails `tests/test_reliability_phase2.py:224` (`AssertionError: 'Core Implementation' != 'Edit app.py'`). `brain_adapter.py:303-314` short-circuits `plan_prompt()` when `os.environ.get("ORCH_FAKE") == "1"` before calling `runner.run_prompt()`. |
| 2 | Cleanup thread exception (`PytestUnhandledThreadExceptionWarning`) | **Confirmed** *(both production bug & test-teardown race)* | **Production bug:** `sandbox.cleanup_run()` (`sandbox.py:438-458`) resolves `repo_root = git_repo_root(cwd)` (`L440`) and later runs `_git(..., ["worktree", "prune"], repo_root)` (`L450`) without re-checking `repo_root.is_dir()` under `_repo_lock` or guarding `NotADirectoryError`; `SessionStore.close()` (`session_store.py:201-210`) signals events without tracking/joining background pipeline threads (`_execute_agents` at `L2086`). **Test-teardown race:** Tests call `st.close()` then immediately delete `self.tmp` via `sandbox._rmtree_win(self.tmp)` while `_finish_pipeline_locked()` (`session_store.py:2696,2706`) invokes `cleanup_run()`, causing Windows `[WinError 267]` inside daemon threads. |
| 3 | Verification records disagree | **Confirmed** | Checked saved logs: `docs/audit_logs/01_fresh_venv_pytest.txt` shows `20 passed`, `docs/audit_logs/final_pytest.txt` shows `39 passed`, `REPORT.txt:131` reports `68 passed, 23 subtests passed`, and current baseline collects `69` tests (`68 passed, 1 failed`). No canonical commit-tied `docs/VERIFICATION.md` exists. |
| 4 | `SessionStore` is a god object | **Partly** *(core Confirmed, minor count diff)* | Audit states `3,079` lines / `62` methods. AST inspection on `session_store.py` shows `class SessionStore` spans `lines 167-3262` (`3,096` lines, `60` methods) in a `3,262`-line file. Extraction pressure (`apply` first in Phase F) is real. |
| 5 | 36 manual deep copies (`json.loads(json.dumps(...))`) | **Partly** *(36 sites Confirmed; claimed leak risk Wrong)* | Exact `36` sites verified at lines `864, 1133, 1252, 1272, 1294, 1389, 1404, 1457, 1494, 1521, 1522, 1599, 1627, 1629, 1689, 1691, 1843, 1845, 1847, 1915, 1917, 1919, 2153, 2691, 2744, 2745, 2766, 2767, 2770, 2771, 2875, 2877, 2908, 2961, 2962, 3230`. **Wrong audit rationale:** a `json.loads(json.dumps(x))` round-trip recursively copies every JSON-serializable nested field—it cannot silently drop a newly added JSON field. **Real risks:** (1) `TypeError` crash if a non-JSON type (`Path`, `set`, `bytes`, custom object) enters `_state`; (2) silent type coercions (`tuple -> list`, integer dict keys `-> str`); (3) JSON serialize/parse CPU overhead on large diffs/logs compared to `copy.deepcopy`. |
| 6 | Hidden worker context (`safety.worker_context`, `run_worker`) | **Partly** *(hidden signature Confirmed; already fails closed on unapproved commands)* | `runner.py:614-620` reads `safety.get_worker_context()` implicitly without parameters on `run_worker()`. However, testing `runner.run_worker(..., verify_cmd='git status')` and `'python -c "print(123)"'` outside any `worker_context` returned `status='fail', verify_exit_code=-1, 'Custom command: needs your approval ...'`. Empty context **fails closed** for unapproved commands (only `DEFAULT_VERIFY_ALLOWLIST` runs, `safety.py:170-230`), though the implicit thread-local contract still lacks explicit parameter passing. |
| 7 | YAML rewrite destroys hand-written comments | **Confirmed** | `model_config.py:263` writes all of `config.yaml` via `yaml.safe_dump(cfg, sort_keys=False)`, which deleted the `# Default off per Phase 5c live eval...` comment above `optimizer.mode` in the working tree diff (`git diff config.yaml`). |
| 8 | Runtime limits duplicated across modules | **Confirmed** | `plan_engine.py:20-27` (`_limits()`), `session_store.py:235-266, 2610-2611`, and `failover.py:261-292` independently parse/clamp `max_parallel_agents`, `max_total_run_sec`, `max_retries` vs `retry.brain_driven.max`, `max_attempts_per_agent`, and `max_retries_per_run`. |
| 9 | Loose status strings | **Confirmed** | Raw strings (`"Idle"`, `"Done"`, `"Needs attention"`, `"Error"`, `"PASS"`, `"NEEDS ATTENTION"`, `"FAIL"`, `"pass"`, `"fail"`, `"retrying"`, `"stopped"`, `"blocked"`, `"timeout"`) are compared across `session_store.py`, `comp_engine.py`, `runner.py`, and `plan_engine.py`; `565f981` fixed one bug from `NEEDS ATTENTION` vs `Needs attention` / `Error`. |
| 10 | Stale workflow documentation | **Confirmed** | `workflow_flow.jsx` cites obsolete `timeout_sec (180s)` (`L96`), `mode=antigravity` (`L24`), `Error (overall=FAIL)` (`L44`), and outdated line numbers (`L20,21,34,36,38`). |
| 11 | Swallowed exceptions in callbacks/pumps | **Partly** | `runner.py:512,517,718,723` silently swallow `activity_callback` and `log_callback` errors (`except Exception: pass`) with zero logging or counter. `session_store.py:395` uses `except Exception:` intentionally to prune closed SSE `(loop, q)` subscribers (`dead.append`), though it logs nothing on unexpected errors. |
| 12 | Hard-coded model exclusions | **Partly** *(Confirmed + module-internal inconsistency)* | `model_config.py:168,236` hard-code `("-free", "3.8-flash", "2.5-flash-lite")`, whereas `model_config.py:227` (`resolve_optimizer_model`) additionally excludes `"3.6-flash"`. |
| 13 | Dead OrchFlow stubs | **Partly** *(Confirmed dead; literal ASCII escape)* | Full-tree grep confirms zero references to `ui_static/{first_line.js,first_line_zws.js,flow_part1.js,flow_test.js,test.js}`. Raw bytes of `first_line_zws.js` are literal ASCII `b'\\u200Fwindow.OrchFlow = (function() {'` (invalid JS, not raw UTF-8 U+200F byte). |
| 14 | Truncation hides useful tail | **Partly** *(location & mechanism diff)* | Audit cited `ui_static/index.html`; model truncation is actually `shortModelName()` in `ui_static/comp.js:88-95`, which ALREADY uses `${tail.slice(0, 15)}..${tail.slice(-7)}` after stripping provider prefix. However, CSS `text-overflow: ellipsis` (`ui_static/styles.css`, 26 rules) clips narrow pills from the right, and file paths (`ui_static/app.js:1930,2084`) lack a head+tail helper, losing trailing filenames. |
| 15 | Empty SSE resync payload | **Confirmed** | `session_store.py:63` emits `{"event": "resync", "data": "{}"}` on `asyncio.QueueFull`, and `ui_static/app.js:2682` blindly triggers `loadState(false)` with no `run_id` or `state_seq`. |

# Verification Report

- **Verdict:** `DIRTY` (refused PASS because working tree had uncommitted changes)
- **Timestamp (UTC):** `2026-12-19T20:38:05Z`
- **Branch / Commit:** `fix/review-findings` @ `e2fdbf8`
- **Dirty working tree:** `true` (6 changed/untracked path(s))
- **Command:** `C:\Users\harsh\agent-orch\.venv\Scripts\python.exe -m pytest -m not live -q --durations=15 -W error::pytest.PytestUnhandledThreadExceptionWarning`
- **ORCH_FAKE:** `1`
- **Duration:** `273.42s`
- **Counts:** passed=`97`, failed=`0`, errors=`0`, skipped=`0` (pytest exit `0`)

## Environment

- **Python:** `3.12.10` (`C:\Users\harsh\agent-orch\.venv\Scripts\python.exe`)
- **OS:** `Windows 11 (Windows-11-10.0.26300-SP0)`
- **Git:** `git version 2.50.1.windows.1`
- **OpenCode:** `opencode v2.5.0`

## Slowest Tests

```text
============================ slowest 15 durations =============================
21.87s call     tests/test_ui_clicks.py::UIClickTests::test_reliability_phase5_clicks_and_xss
19.32s call     tests/test_reliability_phase2.py::Phase2TimeoutAndPartialTests::test_timeout_validation_and_partial_work_capture_resume
12.90s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_09_overlap_fixes_rename_scope_auto_retry_and_ask_brain
11.95s call     tests/test_reliability_phase2.py::Phase2TimeoutAndPartialTests::test_resume_partial_never_and_auto_policies
10.92s call     tests/test_reliability_phase4.py::Phase4ReviewAndPlannerTests::test_4c_planner_fallback_honesty_never_auto_approves_and_retry_planning
10.37s call     tests/test_reliability_phase4.py::Phase4ReviewAndPlannerTests::test_4d_one_comp_report_and_review_per_attempt_group_and_resend
9.51s call     tests/test_ui_clicks.py::UIClickTests::test_d_ui_state_project_switch_race_and_malformed
8.70s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_08_brain_link_fallback_handoff_failure_and_resend
7.94s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_01_split_happy_path_through_brain_final
7.93s call     tests/test_phase3_correctness.py::Phase3CorrectnessTests::test_3a_three_agent_split_conflict_never_silently_merged_and_manual_resolve
7.92s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_02_split_overlapping_edits_conflict_resolve_verify_final
7.15s call     tests/test_ui_clicks.py::UIClickTests::test_interactive_ui_flows
6.20s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_03_race_three_candidates_pick_winner_brain_review_final
6.00s call     tests/test_optimizer_pipeline.py::OptimizerPipelineE2ETests::test_5a_controllable_failures_injection_and_secret_redaction
5.83s call     tests/test_reliability_phase3.py::Phase3AutoRetryTests::test_wait_then_retry_and_stop_cancels_pending_timer
97 passed, 1 warning, 23 subtests passed in 272.11s (0:04:32)
```

## Dirty Tree Entries Seen Before Verification

```text
?? docs/DPR_2026-12-19.md
?? docs/DPR_2026-12-19.pdf
?? docs/INTERFERENCE_CHECK.md
?? docs/STRUCTURE_QA.txt
?? "docs/screenshots/ui_1024x768_demo_race copy.png"
?? tests/tools/
```

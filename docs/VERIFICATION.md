# Verification Report

- **Verdict:** `PASS`
- **Timestamp (UTC):** `2026-12-19T22:25:28Z`
- **Branch / Commit:** `fix/split-verify-and-isolation` @ `c02a4ad`
- **Dirty working tree:** `false` (0 changed/untracked path(s))
- **Command:** `C:\Users\harsh\agent-orch\.venv\Scripts\python.exe -m pytest -m not live -q --durations=15 -W error::pytest.PytestUnhandledThreadExceptionWarning`
- **ORCH_FAKE:** `1 (defaulted by verify.py)`
- **Duration:** `335.39s`
- **Counts:** passed=`110`, failed=`0`, errors=`0`, skipped=`0` (pytest exit `0`)

## Environment

- **Python:** `3.12.10` (`C:\Users\harsh\agent-orch\.venv\Scripts\python.exe`)
- **OS:** `Windows 11 (Windows-11-10.0.26300-SP0)`
- **Git:** `git version 2.50.1.windows.1`
- **OpenCode:** `opencode v2.5.0`

## Slowest Tests

```text
============================ slowest 15 durations =============================
23.96s call     tests/test_ui_clicks.py::UIClickTests::test_reliability_phase5_clicks_and_xss
20.11s call     tests/test_reliability_phase2.py::Phase2TimeoutAndPartialTests::test_timeout_validation_and_partial_work_capture_resume
13.81s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_09_overlap_fixes_rename_scope_auto_retry_and_ask_brain
12.43s call     tests/test_opencode_injection.py::OpenCodeInjectionSafetyTests::test_concurrent_3_agent_split_and_race_no_race_on_injected_config
12.35s call     tests/test_reliability_phase2.py::Phase2TimeoutAndPartialTests::test_resume_partial_never_and_auto_policies
11.15s call     tests/test_reliability_phase4.py::Phase4ReviewAndPlannerTests::test_4c_planner_fallback_honesty_never_auto_approves_and_retry_planning
11.11s call     tests/test_reliability_phase4.py::Phase4ReviewAndPlannerTests::test_4d_one_comp_report_and_review_per_attempt_group_and_resend
10.66s call     tests/test_ui_clicks.py::UIClickTests::test_d_ui_state_project_switch_race_and_malformed
9.61s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_08_brain_link_fallback_handoff_failure_and_resend
9.54s call     tests/test_split_dependencies.py::SplitDependenciesTests::test_repro_isolated_verify_fails_without_dep_and_plan_links_and_passes
8.80s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_01_split_happy_path_through_brain_final
8.28s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_02_split_overlapping_edits_conflict_resolve_verify_final
8.23s call     tests/test_phase3_correctness.py::Phase3CorrectnessTests::test_3a_three_agent_split_conflict_never_silently_merged_and_manual_resolve
7.34s call     tests/test_ui_clicks.py::UIClickTests::test_interactive_ui_flows
6.66s call     tests/test_e2e_orch.py::AgentOrchE2ETests::test_03_race_three_candidates_pick_winner_brain_review_final
110 passed, 1 warning, 25 subtests passed in 334.06s (0:05:34)
```

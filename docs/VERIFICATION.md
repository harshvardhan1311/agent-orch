# Verification Report

- **Verdict:** `PASS`
- **Timestamp (UTC):** `2026-12-19T21:51:56Z`
- **Branch / Commit:** `fix/split-verify-and-isolation` @ `edebda4`
- **Dirty working tree:** `false` (0 changed/untracked path(s))
- **Command:** `C:\Users\harsh\agent-orch\.venv\Scripts\python.exe -m pytest -m unit -q --durations=15 -W error::pytest.PytestUnhandledThreadExceptionWarning`
- **ORCH_FAKE:** `1 (defaulted by verify.py)`
- **Duration:** `104.56s`
- **Counts:** passed=`74`, failed=`0`, errors=`0`, skipped=`0` (pytest exit `0`)

## Environment

- **Python:** `3.12.10` (`C:\Users\harsh\agent-orch\.venv\Scripts\python.exe`)
- **OS:** `Windows 11 (Windows-11-10.0.26300-SP0)`
- **Git:** `git version 2.50.1.windows.1`
- **OpenCode:** `opencode v2.5.0`

## Slowest Tests

```text
============================ slowest 15 durations =============================
12.83s call     tests/test_opencode_injection.py::OpenCodeInjectionSafetyTests::test_concurrent_3_agent_split_and_race_no_race_on_injected_config
9.90s call     tests/test_split_dependencies.py::SplitDependenciesTests::test_repro_isolated_verify_fails_without_dep_and_plan_links_and_passes
6.43s call     tests/test_split_dependencies.py::SplitDependenciesTests::test_unlinked_non_isolated_verify_reruns_on_integration_and_reports_depends_on
5.22s call     tests/test_phase1_safety.py::Phase1SafetyTests::test_1a_redaction_every_pattern_every_sink
4.95s call     tests/test_unit_core.py::CoreUnitTests::test_g_worker_isolation_opencode_policy_and_metadata_tripwire
4.57s call     tests/test_unit_core.py::CoreUnitTests::test_d2_real_workspace_tamper_detection
4.48s call     tests/test_unit_core.py::CoreUnitTests::test_b_home_git_manifest_receipt_pipeline_and_warnings
4.33s call     tests/test_app_contracts.py::AgentOrchContractTests::test_final_run_state_matches_comp_overall_contract
3.83s call     tests/test_opencode_injection.py::OpenCodeInjectionSafetyTests::test_injected_config_never_in_files_changed_diffs_comp_or_apply
3.39s call     tests/test_doctor.py::DoctorTests::test_doctor_fail_exits_nonzero_and_live_requires_confirmation
3.35s call     tests/test_app_contracts.py::AgentOrchContractTests::test_split_auto_flow_single_agent_retry_and_persistence
2.39s call     tests/test_retry_agent_hygiene.py::RetryAgentHygieneTests::test_pass_overall_ignores_retry_agent_and_logs_once_as_advisory
2.26s call     tests/test_phase1_safety.py::Phase1SafetyTests::test_1d_pid_registry_stale_kill_and_job_object
2.15s call     tests/test_phase2_brain.py::Phase2BrainTests::test_strict_retry_agent_ignores_unknown_and_labels_engine
2.01s call     tests/test_opencode_injection.py::OpenCodeInjectionSafetyTests::test_crash_recovery_restores_and_cleans_on_next_server_start
74 passed, 36 deselected, 1 warning, 12 subtests passed in 103.16s (0:01:43)
```

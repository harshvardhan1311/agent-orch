# Fake / Live Divergence Inventory (`ORCH_FAKE=1`)

Generated in Phase B5. Lists every production `ORCH_FAKE` branch in top-level `*.py` modules, what live behavior it replaces, and whether its live-path parser/classifier is covered by recorded fixture tests or remains `UNVERIFIED`.

| File:Line | What `ORCH_FAKE=1` replaces | Live-path verification status |
|---|---|---|
| `brain_adapter.py:312` | Replaces `failover.run_prompt_with_failover` + `runner.run_prompt` + JSON plan parser in `StandaloneBrainAdapter.plan_prompt` with a deterministic 2-section template. | **VERIFIED** via `prompt_fn` injection in `tests/test_recorded_fixtures.py` (`valid_plan.json`, `markdown_wrapped_plan.txt`, `malformed_plan.txt`) and `tests/test_reliability_phase2.py::FailoverUnitTests`. |
| `brain_adapter.py:563-566` | Replaces `failover.run_prompt_with_failover` + `runner.run_prompt` + `parse_retry_agent_line` in `StandaloneBrainAdapter.review` with `_deterministic_review` (or `[FAKE_BRAIN_FAIL]`). | **VERIFIED** via `prompt_fn` injection in `tests/test_recorded_fixtures.py` (`retry_agent_wrapped.txt`) and `tests/test_reliability_phase2.py::FailoverUnitTests`. |
| `brain_adapter.py:681` | Replaces `failover.run_prompt_with_failover` in `StandaloneBrainAdapter.resolve_conflict` with line-dedup merge. | **UNVERIFIED** (fence-stripping regex in live conflict prompt call has no recorded live merge fixture). |
| `brain_adapter.py:765-780` | Replaces Antigravity Language Server HTTP `ListConversations` handshake in `AntigravityBrainAdapter.check_link`. | **PARTIAL / HANDOFF-ONLY VERIFIED** against real LS in earlier Phase 0 probe (`docs/archive/bd29270_probe/`); error/timeout branches simulated. |
| `brain_adapter.py:824-827` | Replaces Antigravity Language Server `CreateConversation` call in `AntigravityBrainAdapter.handoff_conversation`. | **PARTIAL** — Phase 0 live check observed delivery (`bd29270_probe`, `ba00b0b_live`), mocked in offline suite. |
| `failover.py:301` | Changes default inter-worker `stagger_sec` from `0.35s` (live) to `0.0s` (`ORCH_FAKE=1`). | **UNVERIFIED** live timing curve (`classify_error` & backoff tested with recorded rate limit/timeout text in `test_recorded_fixtures.py`). |
| `model_config.py:71` | Replaces `subprocess.run([opencode_bin, "models"])` discovery with `config.yaml` `_preset_models(cfg)`. | **UNVERIFIED** live `opencode models` stdout edge cases during offline suite (covered live separately during `orch doctor` / `orch workers`). |
| `optimizer.py:540-546`, `725`, `737-738` | Replaces `failover.run_prompt_with_failover` + `runner.run_prompt` inside `optimize_prompt` with `_run_fake_optimizer` (`[FAKE_OPT_*]`). | **VERIFIED** live failover & JSON schema/repair pipeline via `prompt_fn` injection in `tests/test_reliability_phase2.py::FailoverUnitTests` and schema tests in `tests/test_optimizer_pipeline.py`; live raw model variance captured in `docs/archive/87003f0_optimizer_eval/eval_results.json`. |
| `runner.py:258-260`, `384-409` | Replaces `opencode run` subprocess execution in `run_prompt` with canned 2-section plan JSON and `[FAKE_LIMIT]` exceptions. | **UNVERIFIED** subprocess stdout/stderr encoding under real CLI failure in offline suite; rate-limit text from `.agent-orch/logs/06db090b.log` and `b9847102.log` verified through `failover.classify_error`. Live `401`/`403` auth & `model_not_found` wire strings are **UNRECORDED ON DISK (UNVERIFIED)**. |
| `runner.py:496`, `524-525`, `579`, `667` | Replaces live `opencode run --auto` worker subprocess (`_run_fake_worker`) including idle hang, stream cap, and exit-status simulation. | **PARTIAL** — hard (`180.66s`) and idle timeout strings match recorded `live_3a`/`live_3b`/`.agent-orch/logs/f9b38d90.json`, while full live OpenCode CLI streaming/exit variations remain **UNVERIFIED** in offline suite. |

## Policy Going Forward

New production code MUST NOT introduce new `ORCH_FAKE` branches; use explicit injectable callables (`prompt_fn` / test doubles) instead.

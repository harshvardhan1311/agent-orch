# Recorded Real Logs & Session Fixtures

These fixtures contain secret-redacted excerpts extracted from real agent-orch logs and archived sessions under `.agent-orch/logs/` and `docs/archive/`:

- `rate_limit_free_usage.log` — Verbatim redacted `.agent-orch/logs/06db090b.log` (`Error: Free usage limit reached...`).
- `rate_limit_retry_after.txt` — Verbatim redacted line documented in `docs/RELIABILITY_DIAGNOSIS.md:48` from archived logs `b9847102.log`/`4c30ab00.log` (`Rate limit exceeded... Please retry in 41s`).
- `timeout_records.json` — Recorded hard timeout (`18s` / `180.66s`), idle timeout (`8s`), and Brain planner timeout (`45s`) strings from `docs/archive/da9445a_reliability_live/live_3a_hard_session.json`, `live_3b_idle_session.json`, `.agent-orch/logs/f9b38d90.json`, and `docs/RELIABILITY_DIAGNOSIS.md:26`.
- `valid_plan.json` — Verbatim raw plan array reconstructed from `docs/archive/da9445a_reliability_live/live_1_session.json` `brain.plan.rows`.
- `markdown_wrapped_plan.txt` — Same recorded `live_1` plan array wrapped in ```` ```json ```` markdown fences (source raw response was stripped before saving `session.json`).
- `malformed_plan.txt` — Reconstructed unescaped-control-character JSON triggering Python `json.loads` `Invalid control character`, reproducing the error recorded in the live UI banner (`Invalid control character at: line 24 column 221 (char 1071)` — raw stdout was not persisted to disk).
- `retry_agent_wrapped.txt` — Verbatim Brain review replies with markdown-wrapped `RETRY_AGENT` lines from `docs/archive/da9445a_reliability_live/live_1_session.json` and `docs/RELIABILITY_DIAGNOSIS.md:80`.

**Not present in archived disk logs (UNRECORDED):** Literal OpenCode provider wire errors for HTTP `401`/`403` authentication failures and `model_not_found`/retired models were not found in `.agent-orch/logs/` or `docs/archive/`. Exact upstream wording for those two cases remains **UNVERIFIED**.

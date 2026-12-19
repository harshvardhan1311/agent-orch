# agent-orch

Local Master-Worker Agent Orchestrator with an MCP server, Typer CLI, and single-screen Mission Control UI powered by OpenCode CLI.

## Install

Tested Python: **3.12.10** on Windows 11 (`requires-python = ">=3.11"`).

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -c constraints.txt -e .[dev]
```

## Run

- **Check workers & CLI config:** `orch workers`
- **Inspect or update models:** `orch models` / `orch models --fast <id> --reasoning <id> --brain <id>`
- **Run one worker task:** `orch run "Add unit tests" --cwd . --tier fast --verify "python -m unittest"`
- **Launch Mission Control UI:** `orch ui --cwd . --port 7860`
- **Print MCP config for IDE / Claude:** `orch mcp-config`
- **Run MCP stdio server directly:** `python server.py`

## Configuration (`config.yaml`)

- `opencode_bin`: OpenCode CLI binary name or path (`opencode`)
- `attach_url`: Optional OpenCode server URL
- `timeout_sec`: Legacy default worker timeout in seconds (`240`)
- `timeouts`: Tier hard timeouts (`fast: 240`, `reasoning: 900`, `brain: 90`, `optimizer: 30`)
- `idle_timeout_sec`: Kill workers that emit zero stdout/stderr/tool activity for N seconds (`120`; actively streaming workers are not killed by idle timeout)
- `resume_partial`: Partial work policy after timeout/limit (`ask | never | auto`, default `ask`)
- `retry`: Automatic infrastructure retry policy and Brain-driven retry cap (`auto`, `max_attempts_per_agent`, `max_retries_per_run`, `backoff`, `rate_limit`, `timeout`, `brain_driven`)
- `concurrency`: Per-model/per-provider throttling (`max_concurrent_per_model: 1`, `max_concurrent_per_provider: 2`, `limited_models: []`)
- `paid_providers` / `paid_provider_confirm`: Require explicit in-UI confirmation before dispatching or failing over to paid providers (`anthropic`, `openai`)
- `chains`: Ordered failover model lists per tier (`fast`, `reasoning`, `brain`, `optimizer`)
- `env_passthrough`: Environment variable names forwarded into restricted `opencode` subprocesses (and scrubbed from logs/state by `redact.py`)
- `verify_allowlist`: Extra verification commands allowed without per-project UI approval
- `max_total_run_sec` / `max_parallel_agents` / `max_retries` / `max_context_tokens` / `max_diff_chars`: Run-wide wall clock (`1800s`), DAG parallelism (`3`), manual/MCP retry cap (`2`), context budget (`12000`), diff cap (`5000`)
- `tiers`: Default model IDs for `brain`, `fast`, `reasoning`, and `optimizer`
- `optimizer`: Prompt optimizer settings (`mode: off|auto|always` [default `off`], `model: auto|<id>`, `timeout_sec: 30`, `min_chars: 400`, `fidelity_check: true`, `max_questions: 3`)
- `model_presets`: Curated model lists shown in the UI and used by `Auto` model routing

## Timeouts, Auto-Retry & Concurrency Caps

- **Idle vs Hard Timeouts:** Workers track stdout/stderr activity timestamps continuously. Silent stalls exceeding `idle_timeout_sec` terminate early as `idle_timeout`; actively streaming workers stay alive up to their tier hard cap (`timeouts.<tier>` or per-agent UI override `3m`/`6m`/`10m`/`15m`). Prior to sandbox cleanup on timeout or rate limit, partial diffs/deletions are saved to `.orch/partial/<run>/` so you can inspect or click **Retry from partial work**.
- **Infrastructure Auto-Retry (`retry`):**
  - `rate_limit`: Cooldowns the failing model (`Retry-After` or backoff), immediately switches to the next healthy chain model if one is available (`prefer_switch: true`), or performs a cancellable countdown wait (up to `wait_if_no_alternative_max_sec: 120`) if none exist.
  - `timeout` / `idle_timeout`: Retries once (`retry.timeout.retries: 1`) with the next healthy chain model and `1.5x` timeout; a second timeout stops with `Needs attention` and recovery actions (`Retry (10 min)`, `Retry with <model>`, `Split this task`, `Retry from partial work`).
  - `auth` / `model_not_found` / `overloaded`: Switched immediately to the next healthy chain model; `verify_failed` is **not** auto-retried by infra retry (handled manually or by opt-in `brain_driven`).
  - **Stop**, **Stop all**, and page refresh respect pending retry timers (`Stop` cancels timers immediately) and every attempt runs in a fresh sandbox with persistent `attempt_history`. Race mode never substitutes a model another candidate already uses.
- **Concurrency Caps (Mitigation, Not a Guarantee):** Parallel workers stagger launches, prefer distinct providers, respect `max_concurrent_per_model` / `max_concurrent_per_provider` (shared with Brain and optimizer calls), and serialize `limited_models`. Because `agent-orch` invokes `opencode` as an external CLI process and cannot observe or throttle individual HTTP requests inside `opencode`, concurrency caps are a **best-effort mitigation, not a hard guarantee** against upstream rate limits.

## Prompt Optimizer (Clarify Stage)

When enabled (`auto` or `always` in `config.yaml` or Brain Settings), an optional pre-planner optimizer runs in Clarify (`Input -> Optimizer -> Brain Plan -> Agents -> comp -> Brain Review -> Output`) using a fast model (`tiers.optimizer`) and a pure-Python Fidelity Guard:

- **What it does:** Extracts `objective`, `constraints`, `assumptions`, `unresolved`, up to 3 `blocking_questions` (one round max), `validation` (forwarded as `acceptance_criteria` to comp/Brain review), `target_files` (validated in-workspace), and a structured `optimized_prompt` without emitting shell commands.
- **Modes & Skip Rules:**
  - `off` (default, per Phase 5c live eval where active runs raised planner tokens `668 -> 1,231` and latency `+6-20s` without net plan quality gain): never calls the optimizer model.
  - `auto`: skips short clear requests deterministically; runs only when `len > min_chars` (`400`), Context files are attached, fenced code/`Traceback`/`>15` lines appear, or `>=3` bullet/numbered goals are present. Trivial/greeting fast paths always skip first.
  - `always`: runs on all non-trivial requests (passthrough rule still reverts verbatim if no structure or >=10% size reduction is added).
  - Any timeout, rate limit, invalid JSON (1 initial + max 1 repair), or dropped path/number/error line (`>20%` missing) falls back to the original prompt transparently.
- **Privacy (Data Sent When Enabled):** Only when enabled and not skipped, `optimizer.build_optimizer_input` sends your redacted `<user_request>`, budget-capped redacted `<attachment>` snippets from the Context tray (excluding `.env`, `*.pem`, `id_rsa`), and a bounded `<workspace_files>` path list to the configured `tiers.optimizer` model. All detected secrets are masked as `[REDACTED]` before leaving localhost.

## Modes & Isolation

- **Split mode:** Each agent runs in an isolated git worktree (`.orch/work/<run>/<agent>` on `orch/<run>/<agent>`, snapshotted from the current dirty workspace via a temporary index without touching `HEAD`) or a temp-dir copy fallback if the project is not a git repo. After completion, `comp` integrates branches into an integration sandbox, detects textual conflicts, runs verification on the merged result, sends a compact `comp_report` to the Brain for review, and applies changes only after explicit confirmation.
- **Race mode:** Up to 3 candidates run the same prompt in parallel isolated sandboxes, are ranked by verification pass, scope cleanliness, diff size, and speed, and are reviewed by the Brain before confirmed apply.

## Safety Model

- **Localhost-only UI & API (`P1-3`):** Binds to `127.0.0.1`, generates a per-launch random `X-Orch-Token` passed to the browser via URL `#token=` fragment (immediately cleared into `sessionStorage`) and written with user-only permissions to `.agent-orch/server.lock` (`0o600` on POSIX, user-only DACL via `icacls` on Windows) for CLI/MCP clients, and requires both a valid `X-Orch-Token` AND a strict `http://127.0.0.1` / `localhost` `Origin` header on every `POST`/`DELETE` route (`GET /api/state` and `/api/events` SSE never include the token; `redact.py` masks it across all sinks). **Honest limit:** Any process already running as the same OS user can read `.agent-orch/server.lock` and issue authenticated localhost mutations.
- **Path & Secret Protection:** Workspace file browsing/context APIs resolve symlinks inside the project root, block path traversal, and exclude sensitive files (`.env`, `*.pem`, `id_rsa`, etc.) by default. Secrets matching API key / CSRF patterns are redacted before reaching UI state or logs.
- **No Unconfirmed Writes:** Drag-and-drop context uploads stay under `.orch/attachments/`. Workspace edits from Race or Split integration are applied only after explicit user confirmation.

## Threat model

- **What the "sandbox" is:** A `git worktree` under `.orch/work/<run>/<agent>` (or a temp-directory file copy for non-git folders) created solely for **merge isolation and conflict detection** — **NOT** an OS, container, or security sandbox.
- **Worker permissions & OpenCode policy (`opencode v2.5.0`):** Live workers invoke `opencode run -m <model> --auto --archived --standalone` under the **host user's Windows permissions** (`Medium Mandatory Level`). Verified `opencode` behavior: CLI flags like `--tools`/`--allow`/`--deny` do not exist, and `OPENCODE_PERMISSION` / `OPENCODE_CONFIG_CONTENT` / `OPENCODE_CONFIG` env vars are ignored by `v2.5.0`, whereas project-local `.opencode/opencode.jsonc` rules ARE enforced on built-in tools (`opencode_permission_restrict: true` blocks built-in `read`/`edit`/`glob`/`grep` outside `cwd`, `*.env`, `*.pem`, `*id_rsa*`, `webfetch`, `websearch`, and `mcp`, and is removed/restored in `finally:` before diffs).
- **What IS detected / enforced:**
  - Unapproved `verify_cmd` execution / shell injection: `shell=False` argv execution, shell metacharacter blocking, default allow-list + explicit per-project UI approval, and fail-closed `WorkerContext`.
  - Secret redaction before persisting logs, SSE, session state, diffs, `comp_report`, handoff summaries, or errors (`redact.py`).
  - Workspace path traversal via HTTP filesystem routes (`fs_utils.py`) and foreign-origin browser requests (`ui_server.py`).
  - Accidental workspace clobbering during Apply (refuses failed verification unless overridden, checks baseline hashes requiring per-file Overwrite, backs up to `.orch/backup/<run>/`, preserves CRLF/LF).
  - Post-run real-workspace tampering: compares pre/post-run workspace file hashes and flags `"Needs attention: worker modified the real workspace"`.
  - Post-run outside-workspace metadata tripwire (`tripwire_paths`: `~/.ssh`, `~/.gitconfig`, `~/.npmrc`, `~/.aws`, `~/.config/gh`, `../.env`): compares existence, `mtime_ns`, and byte size via `lstat()` **without ever reading file contents**, and flags `"Needs attention: worker touched <path>"`.
- **What is NOT prevented or detected:**
  - OpenCode's `shell` tool runs with host user OS rights, so shell commands (PowerShell/Python/`cmd`) can read/write arbitrary user files outside the workspace or access the network (external tampering is only detected **post-run** for configured `tripwire_paths`, not blocked at syscall level, and silent reads outside the workspace are undetected).
  - Real-time prevention against OS-level malware or unmonitored user directories; OS containers/Low-IL/WSL2/Windows Sandbox are not implemented (see `docs/WORKER_ISOLATION.md`).
- **Platform support (verified matrix):** Tested **only on Windows 11** (`Python 3.12.10`, `git version 2.50.1.windows.1`, `opencode v2.5.0`, Win32 Job Objects & `taskkill`). Linux/macOS execution paths are **UNVERIFIED**.

## Tests

```powershell
# Fast tier (<60s): compileall + unit/contract tests (ORCH_FAKE=1)
.\scripts\check.ps1

# Optional pre-push git hook (run manually if you want local pre-push gating)
# .\scripts\install-hooks.ps1

# Full verification report -> docs/VERIFICATION.md (requires clean git tree for PASS)
$env:ORCH_FAKE = "1"
.\.venv\Scripts\python.exe scripts/verify.py

# Full deterministic test suite with fake workers and Brain
$env:ORCH_FAKE = "1"
.\.venv\Scripts\python.exe -m pytest -v

# Headless Chrome/Edge layout verification (requires server running)
.\.venv\Scripts\python.exe tests/ui_layout_check.py
```

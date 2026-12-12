# agent-orch

Local Master-Worker Agent Orchestrator with an MCP server, Typer CLI, and single-screen Mission Control UI powered by OpenCode CLI.

## Install

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .[dev]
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
- `timeout_sec`: Per-worker timeout in seconds
- `max_diff_chars`: Diff capture character budget
- `tiers`: Default model IDs for `brain`, `fast`, and `reasoning`
- `model_presets`: Curated model lists shown in the UI and used by `Auto` model routing

## Modes & Isolation

- **Split mode:** Each agent runs in an isolated git worktree (`.orch/work/<run>/<agent>` on `orch/<run>/<agent>`, snapshotted from the current dirty workspace via a temporary index without touching `HEAD`) or a temp-dir copy fallback if the project is not a git repo. After completion, `comp` integrates branches into an integration sandbox, detects textual conflicts, runs verification on the merged result, sends a compact `comp_report` to the Brain for review, and applies changes only after explicit confirmation.
- **Race mode:** Up to 3 candidates run the same prompt in parallel isolated sandboxes, are ranked by verification pass, scope cleanliness, diff size, and speed, and are reviewed by the Brain before confirmed apply.

## Safety Model

- **Localhost-only UI & API:** Binds to `127.0.0.1` and enforces `Origin` checks on browser requests.
- **Path & Secret Protection:** Workspace file browsing/context APIs resolve symlinks inside the project root, block path traversal, and exclude sensitive files (`.env`, `*.pem`, `id_rsa`, etc.) by default. Secrets matching API key / CSRF patterns are redacted before reaching UI state or logs.
- **No Unconfirmed Writes:** Drag-and-drop context uploads stay under `.orch/attachments/`. Workspace edits from Race or Split integration are applied only after explicit user confirmation.

## Tests

```powershell
# Unit + deterministic E2E suite (no external model calls)
$env:ORCH_FAKE = "1"
.\.venv\Scripts\python.exe -m pytest -v

# Headless Chrome/Edge layout verification (requires server running)
.\.venv\Scripts\python.exe tests/ui_layout_check.py
```

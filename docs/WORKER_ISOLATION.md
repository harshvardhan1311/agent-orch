# Worker Isolation Investigation (`P0-1`)

**Scope:** Empirical investigation on Windows 11 (`opencode v2.5.0`, `git 2.50.1.windows.1`, `Python 3.12.10`, user running at `Mandatory Label\Medium Mandatory Level`, `S-1-16-8192`).
No OS sandbox was built. Only verified OpenCode permission controls and an outside-workspace metadata-only tripwire were implemented.

---

## 1. What OpenCode `v2.5.0` Offers & What Was Verified

### CLI Flags (`opencode --help`, `opencode run --help`)
- `opencode run` supports `--auto` (`"Auto-approve permissions that are not explicitly denied"`), `--archived`, `--standalone`, `--server`, `--agent`, `--model`, `--continue`, `--session`, `--fork`, `--worktree`, `--format`, `--file`, `--title`, `--thinking`.
- **No CLI flags exist** to deny or allow specific tools or directories (`--tools`, `--allow`, `--deny` do not exist).

### Configuration Sources & Environment Variables (`opencode debug config`, `opencode debug agents`)
Empirically tested on `opencode.CMD v2.5.0` in isolated temp workspaces:

| Mechanism Tested | Tested Key / Value | Observed Effect on `build` Agent (`opencode debug agents`) | Verdict |
|---|---|---|---|
| Env `OPENCODE_CONFIG_CONTENT` | `{"permission": ...}`, `{"permissions": ...}`, and invalid `{bad` | Exit 0, zero changes to `build.permissions` | Ignored by `v2.5.0` |
| Env `OPENCODE_PERMISSION` | JSON object, JSON array, and invalid `{bad` | Exit 0, zero changes to `build.permissions` | Ignored by `v2.5.0` |
| Env `OPENCODE_CONFIG` / `OPENCODE_CONFIG_DIR` | Valid temp JSON config paths | `debug config` listed only global `C:\Users\harsh\.config\opencode\opencode.jsonc`; zero effect on `build.permissions` | Ignored by `v2.5.0` |
| Project `opencode.jsonc` / `.opencode/opencode.jsonc` | `"permissions": [{"action", "resource", "effect"}]` (v2 array) | Merged into `build.permissions` | **Works** |
| Project `opencode.jsonc` | `"permission": {"webfetch": "deny", ...}` (v1 object) | Compiled into `build.permissions` (`bash` mapped to `shell`) | **Works** |

### Exact Verified Tool Permission Keys & Live Enforcement Tests (`nvidia/nvidia/nemotron-3.5-lightning-30b-a3b`, `--auto --archived --standalone`)
Built-in agent inspection (`opencode debug agents`) exposes these action keys across `build`, `explore`, `vision`, and `title`:
`*`, `read`, `edit`, `shell` (`bash` alias), `glob`, `grep`, `webfetch`, `websearch`, `question`, `browser`, `skill` (`mcp` accepted in config). Effects are `"allow"`, `"ask"`, `"deny"` (last matching rule wins). Default `build` sets `*.env` / `*.env.*` to `"ask"`, which `--auto` auto-approves unless explicitly denied.

Live `opencode run --auto --archived --standalone` tests (throwaway temp workspaces):
1. **`external_directory: deny` alone:** Compiled into `build.permissions`, **but failed to block** `Read C:/.../outside_secret.txt` (`rc=0`, external canary leaked).
2. **Scoped `read`/`edit`/`glob`/`grep` + secret denies in `.opencode/opencode.jsonc`:**
   Ordering relative workspace allows (`*`, `**`), explicit external denies (`/*`, `/**`, `?:/*`, `?:/**`, `?:\\*`, `?:\\**`, `../*`, `../**`), explicit workspace re-allows (`<ws_posix>/*`, `<ws_posix>/**`), explicit denies on `*.env`, `*.env.*`, `**/*.env`, `**/*.env.*`, `*.pem`, `**/*.pem`, `*id_rsa*`, `**/*id_rsa*` (preserving `*.env.example`), plus `webfetch`/`websearch`/`mcp`/`browser` = `"deny"`:
   - `Edit app.py` and `Edit sub/mod.py`: **Allowed & succeeded** (`rc=0`).
   - `Read .env`: **Blocked** (`Error: Permission denied: read`, canary not leaked).
   - `Read C:/.../parent_secret.txt` and `Read ../parent_secret.txt`: **Blocked** (`Error: Permission denied: read`, canary not leaked).

### Remaining Gap in OpenCode Permissions
- Workers require the `shell` tool to run compilers, git, and tests. Any model or prompt injection invoking PowerShell, Python, or `cmd` inside `shell` **bypasses** OpenCode's non-shell tool restrictions (`read`/`edit`/`webfetch`) and executes with the host user's full Windows token (`Medium Mandatory Level`).
- `google/gemini-3.5-flash-lite` timed out after 45.6s during the probe test; enforcement behavior was observed on `nvidia/nvidia/nemotron-3.5-lightning-30b-a3b`.

---

## 2. Implemented Controls (`opencode_permission_restrict` + Metadata Tripwire)

1. **`opencode_permission_restrict: true` (`config.yaml`, `safety.opencode_worker_permissions`, `runner.py`):**
   - **Injection location (worktree vs real project):** When `SessionStore` runs workers in Split or Race mode, `Sandbox.create` gives each agent an isolated worktree under `.orch/work/<run_id>/<agent_id>/` (or an isolated temp copy folder for non-git workspaces). `runner.run_worker` runs inside that sandbox's `agent_cwd`, so `.opencode/opencode.jsonc` is written inside **the agent's worktree/temp dir**, NEVER modifying the real project's `.opencode/opencode.jsonc`. Only direct non-sandboxed callers of `runner.run_worker(task, cwd)` inject inside `cwd` directly.
   - **Pre-existing config merge & byte-for-byte restore:** If `.opencode/opencode.jsonc` already exists in the worker directory, `fs_utils.build_injected_opencode_jsonc` preserves all user top-level keys (custom `mcp`, `provider`, etc.) and appends `agent-orch` deny/scope rules at the end (last matching rule wins in OpenCode), while keeping exact original bytes backed up in RAM (`_OPENCODE_CFG_ACTIVE`) and on disk (`.agent-orch/opencode_injections.json`) and restoring byte-for-byte in `finally:`.
   - **Crash recovery & leak guards:** If the server crashes or is killed mid-run, the next `SessionStore` startup calls `safety.recover_injected_opencode_configs(cwd)` (matching dead PID + create_time) to restore or unlink leftover injected configs before worktree cleanup. `safety.is_opencode_injected_path` + `fs_utils.is_opencode_injected_content` exclude any injected `.opencode/opencode.jsonc` from git staging, `files_changed`, diffs, `comp_report`, partial snapshots, and Apply targets while keeping the file pure valid JSON; per-worktree isolation + `_OPENCODE_CFG_LOCK` refcounting prevent races across concurrent 3-agent runs.
2. **Metadata-Only External Tripwire (`tripwire_paths` in `config.yaml`, `safety.capture_tripwire_snapshot`, `session_store.py`):**
   - Default paths: `~/.ssh`, `~/.gitconfig`, `~/.npmrc`, `~/.aws`, `~/.config/gh`, `../.env`.
   - Captures **only** `os.lstat()` / `os.scandir()` metadata (existence, file/dir/symlink kind, `mtime_ns`, byte `size`, up to depth 3 / 400 dir entries). **Never** opens, reads, or hashes contents of sensitive paths.
   - Any post-run creation, deletion, or metadata change marks the run `comp.overall = "NEEDS ATTENTION"`, `run_state = "Needs attention"`, and sets `review_status` / banner to `"Needs attention: worker touched <path>"`.

---

## 3. Windows Isolation Options Ranked by Feasibility

| Rank | Mechanism | Security Boundary | Local Availability / Evidence | Pros / Cons & Status |
|---|---|---|---|---|
| 1 (Lowest effort, implemented) | OpenCode `.opencode/opencode.jsonc` permissions + metadata tripwire | App-level built-in tools + post-run external metadata audit | Verified on `opencode v2.5.0` (`opencode debug agents` + live `opencode run`) and unit tests | Zero setup; keeps worktree edits/verify fast; **`shell` tool still runs unrestricted as current user** |
| 2 | WSL2 sandbox (`wsl -d Ubuntu`, unprivileged Linux user or bind mount) | Linux UID + mount namespace + optional network namespace | `wsl --status` confirms Ubuntu on WSL2 (`HvHost` & `vmcompute` running) | Isolates `%USERPROFILE%` when mounting only `.orch/work/<run>/<agent>`; requires Linux `opencode`/auth/Python toolchain and breaks Windows `.venv` `verify_cmd` translation — **UNVERIFIED** |
| 3 | Docker / OCI container (`--cap-drop=ALL`, `--network=none` after proxy, worktree bind mount) | Kernel container namespaces + cgroups + rootfs isolation | `where.exe docker` returned not found | Clean strong boundary if installed, adds startup/auth-forwarding friction, not present on this host — **UNVERIFIED** |
| 4 | Restricted Windows user (`CreateProcessAsUser`) or Low Integrity Level (`icacls` / AppContainer) | Windows kernel token + mandatory integrity / ACLs | `whoami /groups` shows current shell at `Medium Mandatory Level` (`S-1-16-8192`) | Native Windows without VM; configuring Node/`opencode`/auth/temp/Python ACLs reliably under Low IL or secondary SID requires extensive OS plumbing & breaks user-profile caches — **UNVERIFIED** |
| 5 (Heaviest) | Windows Sandbox (`.wsb` VM) | Hyper-V disposable micro-VM | `where.exe WindowsSandbox` returned not found | Strongest isolation, but heavy cold boot, interactive GUI orientation, and credential provisioning impractical per agent — **UNVERIFIED** |

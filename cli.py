import sys

if sys.version_info < (3, 11):
    sys.stderr.write(
        f"agent-orch requires Python 3.11 or newer (found {sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}). "
        "Please install Python 3.11+ and recreate .venv.\n"
    )
    raise SystemExit(1)

import json
from pathlib import Path
import shutil
import typer

_APP_ROOT = str(Path(__file__).resolve().parent)
if _APP_ROOT not in sys.path:
    sys.path.insert(0, _APP_ROOT)

import model_config
import runner
import safety
import sandbox

app = typer.Typer(help="Local Master-Worker Agent Orchestrator CLI.")


def _venv_python(project_dir: Path) -> Path:
    for candidate in (
        project_dir / ".venv" / "Scripts" / "python.exe",
        project_dir / ".venv" / "bin" / "python",
    ):
        if candidate.is_file():
            return candidate.resolve()
    return Path(sys.executable).resolve()


@app.command()
def workers() -> None:
    """Print configured worker tiers and resolved opencode binary path."""
    cfg = runner.load_config()
    opencode_bin = cfg.get("opencode_bin", "opencode")
    payload = {
        "opencode_bin": opencode_bin,
        "opencode_path": shutil.which(opencode_bin) or "",
        "attach_url": str(cfg.get("attach_url", "")),
        "tiers": cfg.get("tiers", {}),
        "tier_sources": model_config.tier_sources(),
        "limits": safety.runtime_limits(cfg),
    }
    typer.echo(json.dumps(payload, indent=2))


@app.command()
def models(
    fast: str | None = typer.Option(None, "--fast", help="Set fast tier model ID in .agent-orch/overrides.yaml."),
    reasoning: str | None = typer.Option(None, "--reasoning", help="Set reasoning tier model ID in .agent-orch/overrides.yaml."),
    brain: str | None = typer.Option(None, "--brain", help="Set standalone brain model ID in .agent-orch/overrides.yaml."),
    scan: bool = typer.Option(False, "--scan", help="Scan all models via `opencode models`."),
) -> None:
    """View, scan, or update active brain, fast, and reasoning worker models."""
    if fast or reasoning or brain:
        updated = model_config.set_tiers(fast=fast, reasoning=reasoning, brain=brain)
        typer.echo(json.dumps(updated, indent=2))
        return
    typer.echo(json.dumps(model_config.list_models(refresh=scan), indent=2))


@app.command()
def run(
    task_spec: str = typer.Argument(..., help="Coding task instructions for the worker."),
    cwd: str = typer.Option(".", "--cwd", help="Working directory for the worker."),
    tier: str = typer.Option("fast", "--tier", help="Model tier from config.yaml."),
    verify: str = typer.Option("", "--verify", help="Optional shell command to verify changes."),
    target_file: list[str] | None = typer.Option(None, "--target-file", "-f", help="Allowed file(s)."),
) -> None:
    """Run a worker on task_spec and print the compact JSON receipt."""
    receipt = runner.run_worker(
        task_spec=task_spec,
        cwd=cwd,
        tier=tier,
        target_files=target_file,
        verify_cmd=verify,
    )
    typer.echo(json.dumps(receipt, indent=2))


@app.command()
def ui(
    cwd: str = typer.Option(".", "--cwd", help="Default workspace directory."),
    port: int = typer.Option(7860, "--port", help="Preferred local port."),
    no_open: bool = typer.Option(False, "--no-open", help="Do not launch browser/app window."),
) -> None:
    """Launch the local agent-orch web UI."""
    import ui_server

    try:
        typer.echo(f"Launching agent-orch UI for {Path(cwd).resolve()}...")
        ui_server.launch_ui(cwd=cwd, port=port, open_window=not no_open)
    except RuntimeError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1)


@app.command(name="mcp-config")
def mcp_config() -> None:
    """Print the MCP server JSON snippet for Antigravity IDE and Claude."""
    project_dir = Path(__file__).resolve().parent
    payload = {
        "mcpServers": {
            "agent-orch": {
                "command": str(_venv_python(project_dir)),
                "args": [str((project_dir / "server.py").resolve())],
            }
        }
    }
    typer.echo(json.dumps(payload, indent=2))


@app.command()
def clean(
    cwd: str = typer.Option(".", "--cwd", help="Workspace directory to inspect or clean."),
    apply: bool = typer.Option(False, "--apply", help="Delete expired artifacts (default is --dry-run)."),
    dry_run: bool = typer.Option(True, "--dry-run/--no-dry-run", help="Preview deletions without removing files."),
    ack: list[str] | None = typer.Option(None, "--ack", help="Run ID(s) to acknowledge so old backups may be pruned."),
) -> None:
    """Inspect or remove expired .orch/ and .agent-orch/ artifacts honoring retention limits."""
    do_apply = bool(apply)
    res = sandbox.clean_workspace(cwd=cwd, apply=do_apply, ack_runs=ack)
    typer.echo(json.dumps(res, indent=2))


@app.command()
def doctor(
    cwd: str = typer.Option(".", "--cwd", help="Workspace directory to diagnose."),
    port: int = typer.Option(7860, "--port", help="UI port to test for availability."),
    live: bool = typer.Option(False, "--live", help="Opt-in live probe call per configured chain model (requires y/N confirmation)."),
) -> None:
    """Run offline (or confirmed --live) diagnostics and save JSON under docs/audit_logs/doctor/."""
    import doctor as orch_doctor

    def _confirm_live(models: list[str]) -> bool:
        typer.echo(
            f"COST & QUOTA WARNING: --live will send 1 tiny prompt call to {len(models)} chain model(s): {', '.join(models)}"
        )
        return typer.confirm("Send live model probe calls now?", default=False)

    report = orch_doctor.run_doctor(
        cwd=cwd,
        port=port,
        live=live,
        confirm_live_fn=_confirm_live if live else None,
    )
    typer.echo(orch_doctor.format_table(report))
    if report.get("overall") == "FAIL":
        raise typer.Exit(code=1)


if __name__ == "__main__":
    app()

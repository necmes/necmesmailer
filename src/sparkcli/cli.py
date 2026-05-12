"""sparkcli CLI entry point — Typer app with --version, doctor (live), run (stub Phase 2), init-himalaya."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from sparkcli import __version__
from sparkcli.config import ConfigError, load_settings
from sparkcli.doctor import render_report, run_all_checks
from sparkcli.himalaya_config import write_himalaya_config
from sparkcli.state import init_db

app = typer.Typer(
    name="sparkcli",
    help="Auto-classement factures email via Himalaya + LLM.",
    pretty_exceptions_enable=False,
    no_args_is_help=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"sparkcli {__version__}")
        raise typer.Exit(0)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = None,
) -> None:
    """sparkcli — run `sparkcli doctor` to verify prerequisites, `sparkcli run` for the pipeline."""
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)


def _load_settings_or_exit(config_path: Path | None = None):
    """Load settings, mapping ConfigError to exit code 2 with a clean error message."""
    try:
        return load_settings(config_path)
    except ConfigError as e:
        typer.secho(f"sparkcli: config error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None


@app.command("doctor")
def doctor(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to sparkcli config.toml (default: ~/.config/sparkcli/config.toml).",
        ),
    ] = None,
) -> None:
    """Verify prerequisites: Himalaya, Ollama, IMAP reachability for each configured mailbox."""
    settings = _load_settings_or_exit(config)

    # Bootstrap state DB (idempotent) — also surfaces write-permission errors early
    try:
        init_db(settings.state_db_path)
    except OSError as e:
        typer.secho(
            f"sparkcli: cannot create state DB at {settings.state_db_path}: {e}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2) from None

    checks = run_all_checks(settings)
    render_report(checks)
    if any(c.status == "fail" for c in checks):
        raise typer.Exit(1)
    raise typer.Exit(0)


@app.command("init-himalaya")
def init_himalaya(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to sparkcli config.toml."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite existing himalaya.toml."),
    ] = False,
) -> None:
    """Generate ~/.config/sparkcli/himalaya.toml from config.toml."""
    settings = _load_settings_or_exit(config)
    target = settings.himalaya_config_path
    if target.exists() and not force:
        typer.secho(
            f"sparkcli: {target} already exists. Use --force to overwrite.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)
    written = write_himalaya_config(settings)
    typer.secho(f"sparkcli: wrote {written}", fg=typer.colors.GREEN)
    raise typer.Exit(0)


@app.command("run")
def run() -> None:
    """Run the fetch → classify → validate → archive pipeline. STUB — implemented in Phase 2+."""
    typer.echo("sparkcli run: Phase 2 TODO — no-op stub.")
    raise typer.Exit(0)


if __name__ == "__main__":
    app()

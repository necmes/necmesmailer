"""sparkcli CLI entry point — Typer app with --version, doctor (stub), run (stub)."""

from __future__ import annotations

from typing import Annotated

import typer

from sparkcli import __version__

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


@app.command("doctor")
def doctor() -> None:
    """Verify prerequisites (Himalaya, Ollama, IMAP reachability). STUB — real checks land in plan 02."""
    typer.secho(
        "sparkcli doctor: not yet implemented (Phase 1 plan 02 wires real checks).",
        fg=typer.colors.YELLOW,
        err=True,
    )
    raise typer.Exit(1)


@app.command("run")
def run() -> None:
    """Run the fetch → classify → validate → archive pipeline. STUB — implemented in Phase 2+."""
    typer.echo("sparkcli run: Phase 2 TODO — no-op stub.")
    raise typer.Exit(0)


if __name__ == "__main__":
    app()

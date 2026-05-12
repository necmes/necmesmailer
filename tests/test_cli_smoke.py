"""Smoke tests for the sparkcli Typer skeleton — proves --help / --version / run / doctor exit codes."""

from __future__ import annotations

from typer.testing import CliRunner

from sparkcli import __version__
from sparkcli.cli import app

runner = CliRunner()


def test_version_constant_is_pinned() -> None:
    assert __version__ == "0.1.0"


def test_help_exits_zero_and_lists_subcommands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    assert "doctor" in result.stdout
    assert "run" in result.stdout


def test_version_flag_prints_version_and_exits_zero() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == f"sparkcli {__version__}"


def test_run_stub_exits_zero_with_phase2_message() -> None:
    result = runner.invoke(app, ["run"])
    assert result.exit_code == 0, result.output
    assert "Phase 2 TODO" in result.stdout


def test_doctor_stub_exits_one_without_traceback() -> None:
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "not yet implemented" in combined
    assert "Traceback" not in combined, "doctor stub leaked a Python traceback"


def test_no_args_shows_help_and_exits_zero() -> None:
    # invoke_without_command=True → with no subcommand, callback prints help and exits 0.
    result = runner.invoke(app, [])
    assert result.exit_code == 0, result.output
    assert "doctor" in result.stdout

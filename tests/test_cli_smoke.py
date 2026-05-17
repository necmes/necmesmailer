"""Smoke tests for the necmesmailer Typer skeleton — proves --help / --version / doctor / init-himalaya exit codes.

Tests for the old `run` (LLM auto pipeline) command were removed when that command
was deleted in favor of the interactive TUI flow (renamed from `triage` to `run`).
The TUI's behavior is covered by tests/test_triage.py.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from necmesmailer import __version__
from necmesmailer.cli import app
from necmesmailer.doctor import DoctorCheck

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
    assert result.stdout.strip() == f"necmesmailer {__version__}"


def test_run_help_lists_mailbox_option() -> None:
    """`run` (interactive TUI) help mentions --mailbox / --config but NOT --dryrun
    (the old LLM-pipeline `run` had --dryrun; the TUI run does not)."""
    result = runner.invoke(app, ["run", "--help"])
    assert result.exit_code == 0, result.output
    assert "--mailbox" in result.stdout
    assert "--dryrun" not in result.stdout


def test_doctor_no_config_exits_two_with_clean_error(tmp_path, monkeypatch) -> None:
    """Doctor exits 2 (config error) when no config file is found — no Python traceback."""
    monkeypatch.setenv("NECMESMAILER_CONFIG_PATH", str(tmp_path / "definitely-missing.toml"))
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 2, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "Traceback" not in combined


def test_no_args_shows_help_and_exits_zero() -> None:
    # invoke_without_command=True → with no subcommand, callback prints help and exits 0.
    result = runner.invoke(app, [])
    assert result.exit_code == 0, result.output
    assert "doctor" in result.stdout


# ---------------------------------------------------------------------------
# Doctor live wiring tests
# ---------------------------------------------------------------------------


def _all_pass(settings):
    return [
        DoctorCheck(name="Himalaya binary", status="pass", detail="version 1.2.0"),
        DoctorCheck(
            name="Himalaya config",
            status="pass",
            detail="himalaya.toml valid (2 account(s))",
        ),
        DoctorCheck(
            name="Ollama running", status="pass", detail="http://localhost:11434"
        ),
        DoctorCheck(name="Ollama model", status="pass", detail="qwen2.5vl:7b pulled"),
        DoctorCheck(
            name="IMAP boite1", status="pass", detail="imap.gmail.com:993 TLS OK"
        ),
        DoctorCheck(
            name="IMAP boite2", status="pass", detail="imap.gmail.com:993 TLS OK"
        ),
    ]


def _one_fail(settings):
    cs = _all_pass(settings)
    cs[3] = DoctorCheck(
        name="Ollama model",
        status="fail",
        detail="not pulled",
        hint="ollama pull qwen2.5vl:7b",
    )
    return cs


def test_doctor_exits_zero_when_all_checks_pass(tmp_path, monkeypatch):
    monkeypatch.setenv("NECMESMAILER_STATE_DB_PATH", str(tmp_path / "state.db"))
    with patch("necmesmailer.cli.run_all_checks", side_effect=_all_pass):
        result = runner.invoke(
            app, ["doctor", "--config", "tests/fixtures/sample_config.toml"]
        )
    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output


def test_doctor_exits_one_when_any_check_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("NECMESMAILER_STATE_DB_PATH", str(tmp_path / "state.db"))
    with patch("necmesmailer.cli.run_all_checks", side_effect=_one_fail):
        result = runner.invoke(
            app, ["doctor", "--config", "tests/fixtures/sample_config.toml"]
        )
    assert result.exit_code == 1, result.output
    assert "Traceback" not in result.output


def test_doctor_exits_two_on_missing_config_file():
    result = runner.invoke(app, ["doctor", "--config", "/nonexistent/path/config.toml"])
    assert result.exit_code == 2, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "config error" in combined.lower()
    assert "Traceback" not in combined


def test_doctor_exits_two_on_invalid_config(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text('[llm]\nbackend = "openai"\n')  # invalid backend + missing mailboxes
    result = runner.invoke(app, ["doctor", "--config", str(bad)])
    assert result.exit_code == 2, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "config error" in combined.lower()
    assert "Traceback" not in combined


# ---------------------------------------------------------------------------
# init-himalaya command tests
# ---------------------------------------------------------------------------


def test_init_himalaya_writes_file(tmp_path, monkeypatch):
    target = tmp_path / "himalaya.toml"
    monkeypatch.setenv("NECMESMAILER_HIMALAYA_CONFIG_PATH", str(target))
    monkeypatch.setenv("NECMESMAILER_STATE_DB_PATH", str(tmp_path / "state.db"))
    result = runner.invoke(
        app, ["init-himalaya", "--config", "tests/fixtures/sample_config.toml"]
    )
    assert result.exit_code == 0, result.output
    assert target.exists()
    content = target.read_text(encoding="utf-8")
    assert "[accounts.boite1]" in content
    assert "[accounts.boite2]" in content
    assert 'backend.encryption.type = "tls"' in content


def test_init_himalaya_refuses_overwrite_without_force(tmp_path, monkeypatch):
    target = tmp_path / "himalaya.toml"
    target.write_text("existing content")
    monkeypatch.setenv("NECMESMAILER_HIMALAYA_CONFIG_PATH", str(target))
    monkeypatch.setenv("NECMESMAILER_STATE_DB_PATH", str(tmp_path / "state.db"))
    result = runner.invoke(
        app, ["init-himalaya", "--config", "tests/fixtures/sample_config.toml"]
    )
    assert result.exit_code == 1
    combined = (result.stdout or "") + (result.stderr or "")
    assert "already exists" in combined
    assert target.read_text() == "existing content"


def test_init_himalaya_overwrites_with_force(tmp_path, monkeypatch):
    target = tmp_path / "himalaya.toml"
    target.write_text("existing content")
    monkeypatch.setenv("NECMESMAILER_HIMALAYA_CONFIG_PATH", str(target))
    monkeypatch.setenv("NECMESMAILER_STATE_DB_PATH", str(tmp_path / "state.db"))
    result = runner.invoke(
        app,
        ["init-himalaya", "--config", "tests/fixtures/sample_config.toml", "--force"],
    )
    assert result.exit_code == 0
    content = target.read_text(encoding="utf-8")
    assert "existing content" not in content
    assert "[accounts.boite1]" in content


def test_help_lists_init_himalaya_command():
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "init-himalaya" in result.stdout


def test_help_does_not_list_grab_command():
    """`grab` was removed when `triage` was renamed to `run`."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "grab" not in result.stdout
    assert "triage" not in result.stdout

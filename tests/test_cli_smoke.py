"""Smoke tests for the sparkcli Typer skeleton — proves --help / --version / run / doctor exit codes."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from sparkcli import __version__
from sparkcli.cli import app
from sparkcli.doctor import DoctorCheck
from sparkcli.llm import ClaudeAuthError, InvoiceMetadata, OllamaUnavailableError
from sparkcli.mail import MailAdapterError
from sparkcli.mail.types import EmailEnvelope
from sparkcli.runner import ClassifiedPdf, MailboxRunResult, RunResult, UnknownMailboxError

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


def test_run_help_lists_dry_run_and_mailbox_options() -> None:
    result = runner.invoke(app, ["run", "--help"])
    assert result.exit_code == 0, result.output
    assert "--dry-run" in result.stdout
    assert "--mailbox" in result.stdout


def test_doctor_no_config_exits_two_with_clean_error(tmp_path, monkeypatch) -> None:
    """Doctor exits 2 (config error) when no config file is found — no Python traceback."""
    monkeypatch.setenv("SPARKCLI_CONFIG_PATH", str(tmp_path / "definitely-missing.toml"))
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
# Plan 02 additions: doctor live wiring tests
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
    # Use sample fixture as config; redirect state_db to tmp_path
    monkeypatch.setenv("SPARKCLI_STATE_DB_PATH", str(tmp_path / "state.db"))
    with patch("sparkcli.cli.run_all_checks", side_effect=_all_pass):
        result = runner.invoke(
            app, ["doctor", "--config", "tests/fixtures/sample_config.toml"]
        )
    assert result.exit_code == 0, result.output
    assert "Traceback" not in result.output
    assert (tmp_path / "state.db").exists()  # init_db ran


def test_doctor_exits_one_when_any_check_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARKCLI_STATE_DB_PATH", str(tmp_path / "state.db"))
    with patch("sparkcli.cli.run_all_checks", side_effect=_one_fail):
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


def test_init_himalaya_writes_file(tmp_path, monkeypatch):
    target = tmp_path / "himalaya.toml"
    monkeypatch.setenv("SPARKCLI_HIMALAYA_CONFIG_PATH", str(target))
    monkeypatch.setenv("SPARKCLI_STATE_DB_PATH", str(tmp_path / "state.db"))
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
    monkeypatch.setenv("SPARKCLI_HIMALAYA_CONFIG_PATH", str(target))
    monkeypatch.setenv("SPARKCLI_STATE_DB_PATH", str(tmp_path / "state.db"))
    result = runner.invoke(
        app, ["init-himalaya", "--config", "tests/fixtures/sample_config.toml"]
    )
    assert result.exit_code == 1
    combined = (result.stdout or "") + (result.stderr or "")
    assert "already exists" in combined
    assert target.read_text() == "existing content"  # not overwritten


def test_init_himalaya_overwrites_with_force(tmp_path, monkeypatch):
    target = tmp_path / "himalaya.toml"
    target.write_text("existing content")
    monkeypatch.setenv("SPARKCLI_HIMALAYA_CONFIG_PATH", str(target))
    monkeypatch.setenv("SPARKCLI_STATE_DB_PATH", str(tmp_path / "state.db"))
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


# ---------------------------------------------------------------------------
# Plan 02-02 — run command wiring tests
# ---------------------------------------------------------------------------


def _make_run_config(tmp_path: Path) -> Path:
    """Write a minimal valid config.toml for run command tests."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[[mailboxes]]\n'
        'name = "boite1"\n'
        'email = "a@gmail.com"\n'
        'auth_type = "app-password"\n'
        'password_source = "env"\n'
        '[[mailboxes]]\n'
        'name = "boite2"\n'
        'email = "b@gmail.com"\n'
        'auth_type = "app-password"\n'
        'password_source = "env"\n'
        f'state_db_path = "{tmp_path / "state.db"}"\n'
        f'himalaya_config_path = "{tmp_path / "himalaya.toml"}"\n'
    )
    return cfg


def test_run_missing_config_exits_2(tmp_path: Path) -> None:
    result = runner.invoke(app, ["run", "--config", str(tmp_path / "nonexistent.toml")])
    assert result.exit_code == 2
    combined = (result.output or "") + (result.stderr or "")
    assert "config error" in combined.lower()
    assert "Traceback" not in combined


def test_run_invokes_run_pipeline_with_correct_args(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_run_config(tmp_path)
    captured: dict = {}

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        captured["dry_run"] = dry_run
        captured["mailbox_filter"] = mailbox_filter
        return RunResult(
            success=True, run_id="x", run_dir=tmp_path, dry_run=dry_run
        )

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(
        app,
        ["run", "--config", str(cfg), "--dry-run", "--mailbox", "boite1"],
    )
    assert result.exit_code == 0, result.output
    assert captured == {"dry_run": True, "mailbox_filter": "boite1"}


def test_run_returns_zero_on_success(tmp_path: Path, monkeypatch) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        return RunResult(
            success=True, run_id="x", run_dir=tmp_path, dry_run=dry_run
        )

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 0


def test_run_returns_nonzero_on_failure(tmp_path: Path, monkeypatch) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        return RunResult(
            success=False, run_id="x", run_dir=tmp_path, dry_run=dry_run
        )

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 1


def test_run_unknown_mailbox_exits_2_no_traceback(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        raise UnknownMailboxError("boite99", ["boite1", "boite2"])

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(
        app, ["run", "--config", str(cfg), "--mailbox", "boite99"]
    )
    assert result.exit_code == 2
    combined = (result.output or "") + (result.stderr or "")
    assert "boite99" in combined
    assert "Traceback" not in combined


def test_run_mail_adapter_error_exits_1_no_traceback(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        raise MailAdapterError("auth failed", mailbox="boite1")

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 1
    combined = (result.output or "") + (result.stderr or "")
    assert "auth failed" in combined
    assert "Traceback" not in combined


# ---------------------------------------------------------------------------
# Phase 3 Plan 03-02 — LLMBackendError mapping + dry-run classification table
# ---------------------------------------------------------------------------


def _make_invoice_metadata_fixture() -> InvoiceMetadata:
    return InvoiceMetadata(
        is_invoice=True,
        document_type="invoice",
        company_raw="Acme SAS",
        company_normalized="Acme",
        invoice_date="2026-05-12",
        raw_date="2026-05-12",
        date_ambiguous=False,
        confidence=0.95,
        reasoning="looks like an invoice",
    )


def _make_smoke_envelope(message_id: str = "msg@example", mailbox_name: str = "boite1") -> EmailEnvelope:
    """Minimal EmailEnvelope for smoke tests that need a ClassifiedPdf."""
    return EmailEnvelope(
        message_id=message_id,
        himalaya_id="1",
        mailbox_name=mailbox_name,
        subject="test invoice",
        sender_email="sender@example.com",
        received_at=datetime(2026, 5, 12, tzinfo=timezone.utc),
    )


def _make_run_result_with_classification(
    tmp_path: Path, dry_run: bool = True
) -> RunResult:
    """Build a RunResult containing one classified PDF for table rendering tests."""
    md = _make_invoice_metadata_fixture()
    classified_pdf = ClassifiedPdf(
        mailbox_name="boite1",
        message_id="msg@example",
        pdf_path=tmp_path / "test.pdf",
        metadata=md,
        envelope=_make_smoke_envelope(),
    )
    mb = MailboxRunResult(
        name="boite1",
        envelopes_found=1,
        new_pdfs_downloaded=1,
        new_pdfs_classified=1,
        classified=[classified_pdf],
    )
    return RunResult(
        success=True,
        run_id="x",
        run_dir=tmp_path,
        dry_run=dry_run,
        per_mailbox=[mb],
    )


def test_run_exits_1_on_llm_backend_error(tmp_path: Path, monkeypatch) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        raise OllamaUnavailableError("Ollama not running at http://localhost:11434")

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 1
    combined = (result.output or "") + (result.stderr or "")
    assert "LLM pre-flight failed" in combined
    assert "Traceback" not in combined


def test_run_appends_ollama_serve_hint_on_ollama_unavailable(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        raise OllamaUnavailableError("Ollama not running at http://localhost:11434")

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    combined = (result.output or "") + (result.stderr or "")
    assert "ollama serve" in combined


def test_run_does_not_append_hint_when_error_message_already_mentions_ollama_serve(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        raise OllamaUnavailableError("Ollama at host - run ollama serve to start")

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    # Use result.output only (CliRunner mix_stderr=True so output already contains both)
    assert result.output.count("ollama serve") == 1


def test_run_dry_run_prints_classification_table(tmp_path: Path, monkeypatch) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        return _make_run_result_with_classification(tmp_path, dry_run=True)

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Classification (dry-run):" in result.output
    assert "Acme" in result.output
    assert "2026-05-12" in result.output


def test_run_dry_run_no_table_when_no_classifications(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        return RunResult(success=True, run_id="x", run_dir=tmp_path, dry_run=True)

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg), "--dry-run"])
    assert result.exit_code == 0
    assert "Classification (dry-run):" not in result.output


def test_run_non_dry_run_does_not_print_classification_table(
    tmp_path: Path, monkeypatch
) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        # Return classified entries but dry_run=False
        return _make_run_result_with_classification(tmp_path, dry_run=False)

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert "Classification (dry-run):" not in result.output


def test_run_exits_1_on_claude_auth_error(tmp_path: Path, monkeypatch) -> None:
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        raise ClaudeAuthError("Invalid Anthropic API key")

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 1
    combined = (result.output or "") + (result.stderr or "")
    assert "Invalid Anthropic API key" in combined
    assert "Traceback" not in combined


def test_run_exits_2_unchanged_for_unknown_mailbox(
    tmp_path: Path, monkeypatch
) -> None:
    """Regression: Phase 2 contract preserved — UnknownMailboxError still maps to exit 2."""
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        raise UnknownMailboxError("boite99", ["boite1", "boite2"])

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(
        app, ["run", "--config", str(cfg), "--mailbox", "boite99"]
    )
    assert result.exit_code == 2
    combined = (result.output or "") + (result.stderr or "")
    assert "boite99" in combined
    assert "Traceback" not in combined


# ---------------------------------------------------------------------------
# Phase 4 Plan 04-02 — exit code 3 wiring + CLI-05 stage output tests
# ---------------------------------------------------------------------------


def test_run_exits_3_when_stdin_not_tty(tmp_path: Path, monkeypatch) -> None:
    """Non-TTY stdin triggers exit 3. 'interactive terminal' in output.

    Injects a fake run_pipeline that calls the real prompt_validation so the
    TTY guard fires. CliRunner's stdin is not a real TTY, so isatty() returns False.
    """
    from sparkcli.ui import ValidationEntry, prompt_validation

    cfg = _make_run_config(tmp_path)
    md = _make_invoice_metadata_fixture()
    env = _make_smoke_envelope()

    def fake_pipeline_that_prompts(settings, *, dry_run=False, mailbox_filter=None, **kwargs):
        # Simulate what run_pipeline does: call prompt_validation after classification.
        # The CliRunner context has non-TTY stdin → prompt_validation raises Exit(3).
        pdf_path = tmp_path / "fake.pdf"
        pdf_path.write_bytes(b"%PDF-1.4 fake")
        entry = ValidationEntry(
            envelope=env,
            metadata=md,
            pdf_path=pdf_path,
            dest_path=tmp_path / "dest.pdf",
            used_fallback_date=False,
        )
        prompt_validation([entry])  # raises typer.Exit(3) since CliRunner stdin is not TTY
        return None  # unreachable

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_pipeline_that_prompts)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 3, f"expected exit 3, got {result.exit_code}. output={result.output}"
    assert "interactive terminal" in result.output


def test_run_exits_3_on_user_cancel(tmp_path: Path, monkeypatch) -> None:
    """UserCancelledError from pipeline → cli exits 3, 'cancelled' in output."""
    from sparkcli.runner import UserCancelledError

    cfg = _make_run_config(tmp_path)

    def fake_pipeline_cancel(settings, *, dry_run=False, mailbox_filter=None, **kwargs):
        raise UserCancelledError("user cancelled at validation gate")

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_pipeline_cancel)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 3, f"expected exit 3, got {result.exit_code}. output={result.output}"
    combined = (result.output or "") + (result.stderr or "")
    assert "cancel" in combined.lower()


def test_run_exits_0_on_accept_all(tmp_path: Path, monkeypatch) -> None:
    """Pipeline succeeds with archived entries → exit 0."""
    from sparkcli.runner import MailboxRunResult, RunResult

    cfg = _make_run_config(tmp_path)

    def fake_pipeline_ok(settings, *, dry_run=False, mailbox_filter=None, **kwargs):
        mb = MailboxRunResult(name="boite1", envelopes_found=1, new_pdfs_classified=1, archived=1)
        return RunResult(success=True, run_id="x", run_dir=tmp_path, dry_run=False, per_mailbox=[mb])

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_pipeline_ok)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 0, f"expected exit 0, got {result.exit_code}. output={result.output}"


def test_run_dry_run_still_prints_classification_table_phase4(tmp_path: Path, monkeypatch) -> None:
    """Phase 3 regression: dry_run=True still shows the classification table (CLI-03)."""
    cfg = _make_run_config(tmp_path)

    def fake_run_pipeline(settings, *, dry_run, mailbox_filter, **kwargs):
        return _make_run_result_with_classification(tmp_path, dry_run=True)

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_run_pipeline)
    result = runner.invoke(app, ["run", "--config", str(cfg), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "Classification (dry-run):" in result.output


def test_run_ko_rejection_path(tmp_path: Path, monkeypatch) -> None:
    """Pipeline with rejected entries returns success=True → exit 0."""
    from sparkcli.runner import MailboxRunResult, RunResult

    cfg = _make_run_config(tmp_path)

    def fake_pipeline_rejected(settings, *, dry_run=False, mailbox_filter=None, **kwargs):
        mb = MailboxRunResult(name="boite1", envelopes_found=1, new_pdfs_classified=1, rejected=1)
        return RunResult(success=True, run_id="x", run_dir=tmp_path, dry_run=False, per_mailbox=[mb])

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_pipeline_rejected)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 0, f"expected exit 0, got {result.exit_code}. output={result.output}"


def test_run_exits_1_on_file_error(tmp_path: Path, monkeypatch) -> None:
    """FileArchiver failures cause success=False → exit 1."""
    from sparkcli.runner import MailboxRunResult, RunResult

    cfg = _make_run_config(tmp_path)

    def fake_pipeline_file_error(settings, *, dry_run=False, mailbox_filter=None, **kwargs):
        mb = MailboxRunResult(name="boite1", envelopes_found=1, new_pdfs_classified=1, file_errors=1)
        return RunResult(success=False, run_id="x", run_dir=tmp_path, dry_run=False, per_mailbox=[mb])

    monkeypatch.setattr("sparkcli.cli.run_pipeline", fake_pipeline_file_error)
    result = runner.invoke(app, ["run", "--config", str(cfg)])
    assert result.exit_code == 1, f"expected exit 1, got {result.exit_code}. output={result.output}"


def test_run_exits_3_import_check() -> None:
    """Static gate: UserCancelledError is imported AND typer.Exit(3) is present in cli.py."""
    import pathlib

    cli_src = pathlib.Path(__file__).parent.parent / "src" / "sparkcli" / "cli.py"
    content = cli_src.read_text()
    assert "UserCancelledError" in content, "UserCancelledError must be imported in cli.py"
    assert "typer.Exit(3)" in content, "typer.Exit(3) must be present in cli.py"

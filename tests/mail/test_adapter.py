"""Unit tests for HimalayaAdapter — mocked subprocess.run, offline-only."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from necmesmailer.config import MailboxConfig, NecmesmailerSettings
from necmesmailer.mail import HimalayaAdapter, MailAdapterError
from necmesmailer.mail.types import EmailEnvelope

FIXTURE_DIR = Path(__file__).parent / "fixtures"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def settings(tmp_path: Path) -> NecmesmailerSettings:
    return NecmesmailerSettings(
        mailboxes=[
            MailboxConfig(name="boite1", email="a@gmail.com", password_source="env"),
        ],
        himalaya_config_path=tmp_path / "himalaya.toml",
        state_db_path=tmp_path / "state.db",
    )


@pytest.fixture
def adapter(settings: NecmesmailerSettings) -> HimalayaAdapter:
    return HimalayaAdapter(settings)


@pytest.fixture
def mailbox(settings: NecmesmailerSettings) -> MailboxConfig:
    return settings.mailboxes[0]


def _completed(
    stdout: str = "", stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _fixture_json(name: str) -> str:
    return (FIXTURE_DIR / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# list_inbox_envelopes — argv and kwargs
# ---------------------------------------------------------------------------


def test_list_inbox_envelopes_builds_correct_argv(
    adapter: HimalayaAdapter,
    settings: NecmesmailerSettings,
    mailbox: MailboxConfig,
) -> None:
    fixture_json = _fixture_json("envelope_list_sample.json")
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(stdout=fixture_json)
        adapter.list_inbox_envelopes(mailbox)
    args, kwargs = mock_run.call_args
    argv = args[0]
    assert argv == [
        "himalaya",
        "-c",
        str(settings.himalaya_config_path),
        "envelope",
        "list",
        "-a",
        "boite1",
        "-f",
        "INBOX",
        "-s",
        "500",
        "--output",
        "json",
    ]


def test_list_inbox_envelopes_uses_capture_output_text_timeout_no_shell(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    fixture_json = _fixture_json("envelope_list_sample.json")
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(stdout=fixture_json)
        adapter.list_inbox_envelopes(mailbox)
    _, kwargs = mock_run.call_args
    assert kwargs["capture_output"] is True
    assert kwargs["text"] is True
    assert kwargs["timeout"] == 30
    assert kwargs["check"] is False
    assert "shell" not in kwargs or kwargs["shell"] is False


# ---------------------------------------------------------------------------
# list_inbox_envelopes — parsing and filtering
# ---------------------------------------------------------------------------


def test_list_inbox_envelopes_parses_fixture(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    fixture_json = _fixture_json("envelope_list_sample.json")
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(stdout=fixture_json)
        result = adapter.list_inbox_envelopes(mailbox)
    # Both fixture entries are returned (Himalaya `has_attachment` is unreliable on Gmail
    # — actual filtering happens at attachment-download + .pdf extension stage).
    assert len(result) == 2
    env = result[0]
    assert isinstance(env, EmailEnvelope)
    # message_id stripped of angle brackets by Pydantic validator
    assert env.message_id == "abc123@mail.gmail.com"
    assert env.himalaya_id == "12345"
    assert env.mailbox_name == "boite1"
    assert env.subject == "Facture Octobre 2026"


def test_list_inbox_envelopes_does_not_filter_has_attachment(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    """All entries are returned regardless of has_attachment flag.

    Rationale: Himalaya 1.2.0 `has_attachment` is unreliable on Gmail (returns false
    even when MIME multipart contains real attachments). Actual filtering happens at
    attachment-download + .pdf extension stage in the runner.
    """
    fixture_data = json.loads(_fixture_json("envelope_list_sample.json"))
    # Fixture has 2 entries: 1 true, 1 false
    assert len(fixture_data) == 2
    fixture_json = json.dumps(fixture_data)
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(stdout=fixture_json)
        result = adapter.list_inbox_envelopes(mailbox)
    # Both pass through — filtering deferred to download stage
    assert len(result) == 2


def test_list_inbox_envelopes_handles_empty_array(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(stdout="[]")
        result = adapter.list_inbox_envelopes(mailbox)
    assert result == []


# ---------------------------------------------------------------------------
# list_inbox_envelopes — error paths
# ---------------------------------------------------------------------------


def test_list_inbox_envelopes_raises_on_nonzero_returncode(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(
            stdout="", stderr="auth failed", returncode=2
        )
        with pytest.raises(MailAdapterError) as exc_info:
            adapter.list_inbox_envelopes(mailbox)
    err = exc_info.value
    assert err.returncode == 2
    assert err.mailbox == "boite1"
    assert err.stderr == "auth failed"
    assert "envelope list failed" in str(err)


def test_list_inbox_envelopes_raises_on_invalid_json(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(stdout="not json")
        with pytest.raises(MailAdapterError) as exc_info:
            adapter.list_inbox_envelopes(mailbox)
    # Error message should mention "parse" or "JSON"
    assert any(word in str(exc_info.value).lower() for word in ["parse", "json"])


def test_list_inbox_envelopes_raises_on_filenotfound(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.side_effect = FileNotFoundError("No such file")
        with pytest.raises(MailAdapterError) as exc_info:
            adapter.list_inbox_envelopes(mailbox)
    assert "not found" in str(exc_info.value).lower()


def test_list_inbox_envelopes_raises_on_timeout(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.side_effect = subprocess.TimeoutExpired(cmd=["himalaya"], timeout=30)
        with pytest.raises(MailAdapterError) as exc_info:
            adapter.list_inbox_envelopes(mailbox)
    assert "timed out" in str(exc_info.value).lower()


# ---------------------------------------------------------------------------
# download_attachments
# ---------------------------------------------------------------------------


def test_download_attachments_creates_dest_dir(
    adapter: HimalayaAdapter,
    settings: NecmesmailerSettings,
    tmp_path: Path,
) -> None:
    dest = tmp_path / "run_id" / "boite1" / "abc"
    assert not dest.exists()
    envelope = EmailEnvelope(
        message_id="x@y",
        himalaya_id="42",
        mailbox_name="boite1",
        subject="s",
        sender_email="from@x.com",
        received_at=datetime.now(tz=timezone.utc),
    )
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed()
        adapter.download_attachments(envelope, dest)
    assert dest.exists() and dest.is_dir()


def test_download_attachments_builds_correct_argv(
    adapter: HimalayaAdapter,
    settings: NecmesmailerSettings,
    tmp_path: Path,
) -> None:
    dest = tmp_path / "attachments"
    envelope = EmailEnvelope(
        message_id="x@y",
        himalaya_id="42",
        mailbox_name="boite1",
        subject="s",
        sender_email="from@x.com",
        received_at=datetime.now(tz=timezone.utc),
    )
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed()
        adapter.download_attachments(envelope, dest)
    args, _ = mock_run.call_args
    argv = args[0]
    assert argv == [
        "himalaya",
        "-c",
        str(settings.himalaya_config_path),
        "attachment",
        "download",
        "-a",
        "boite1",
        "42",
        "--downloads-dir",
        str(dest),
    ]


def test_download_attachments_returns_files_in_dest(
    adapter: HimalayaAdapter,
    tmp_path: Path,
) -> None:
    dest = tmp_path / "attachments"
    envelope = EmailEnvelope(
        message_id="x@y",
        himalaya_id="42",
        mailbox_name="boite1",
        subject="s",
        sender_email="from@x.com",
        received_at=datetime.now(tz=timezone.utc),
    )
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed()
        # Simulate files written by himalaya
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "invoice.pdf").write_bytes(b"%PDF-1.4")
        (dest / "image.png").write_bytes(b"\x89PNG")
        result = adapter.download_attachments(envelope, dest)
    assert len(result) == 2
    assert all(isinstance(p, Path) for p in result)
    filenames = {p.name for p in result}
    assert filenames == {"invoice.pdf", "image.png"}


def test_download_attachments_raises_on_nonzero_returncode(
    adapter: HimalayaAdapter,
    tmp_path: Path,
) -> None:
    dest = tmp_path / "attachments"
    envelope = EmailEnvelope(
        message_id="x@y",
        himalaya_id="42",
        mailbox_name="boite1",
        subject="s",
        sender_email="from@x.com",
        received_at=datetime.now(tz=timezone.utc),
    )
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(stdout="", stderr="not found", returncode=1)
        with pytest.raises(MailAdapterError) as exc_info:
            adapter.download_attachments(envelope, dest)
    assert exc_info.value.returncode == 1


# ---------------------------------------------------------------------------
# health_check
# ---------------------------------------------------------------------------


def test_health_check_calls_folder_list_on_success(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    """health_check does NOT raise on success (returncode=0)."""
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(stdout='["INBOX","Sent"]')
        adapter.health_check(mailbox)  # must not raise
    args, _ = mock_run.call_args
    argv = args[0]
    assert "folder" in argv
    assert "list" in argv


def test_health_check_raises_on_nonzero_returncode(
    adapter: HimalayaAdapter,
    mailbox: MailboxConfig,
) -> None:
    with patch("necmesmailer.mail.himalaya.subprocess.run") as mock_run:
        mock_run.return_value = _completed(
            stdout="", stderr="connection refused", returncode=1
        )
        with pytest.raises(MailAdapterError):
            adapter.health_check(mailbox)

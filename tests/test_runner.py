"""Unit tests for sparkcli.runner — pipeline orchestrator with fake MailAdapter."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from sparkcli.config import MailboxConfig, SparkCliSettings
from sparkcli.mail.adapter import MailAdapter, MailAdapterError
from sparkcli.mail.types import EmailEnvelope
from sparkcli.runner import (
    UnknownMailboxError,
    compute_sha256,
    make_run_dir,
    run_pipeline,
)
from sparkcli.state import init_db, mark_downloaded


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


def _make_envelope(
    message_id: str,
    himalaya_id: str,
    mailbox_name: str,
    subject: str = "Invoice",
) -> EmailEnvelope:
    return EmailEnvelope(
        message_id=message_id,
        himalaya_id=himalaya_id,
        mailbox_name=mailbox_name,
        subject=subject,
        sender_email="sender@example.com",
        received_at=datetime(2026, 5, 12, tzinfo=timezone.utc),
    )


class FakeMailAdapter(MailAdapter):
    """Controllable in-memory adapter for runner unit tests.

    - envelopes_by_mailbox: dict mapping mailbox name → list of envelopes returned
    - pdf_bytes_by_envelope: mapping himalaya_id → bytes written as <id>.pdf on download
    - download_errors: mapping himalaya_id → MailAdapterError raised on download_attachments
    - list_errors: set of mailbox names that raise on list_inbox_envelopes
    - extra_files: mapping himalaya_id → list[tuple[str, bytes]] extra (name, bytes) files
    """

    def __init__(self) -> None:
        self.envelopes_by_mailbox: dict[str, list[EmailEnvelope]] = {}
        self.pdf_bytes_by_envelope: dict[str, bytes] = {}
        self.download_errors: dict[str, MailAdapterError] = {}
        self.list_errors: set[str] = set()
        self.extra_files: dict[str, list[tuple[str, bytes]]] = {}
        self.list_calls: list[str] = []
        self.download_calls: list[str] = []

    def list_inbox_envelopes(self, mailbox: MailboxConfig) -> list[EmailEnvelope]:
        self.list_calls.append(mailbox.name)
        if mailbox.name in self.list_errors:
            raise MailAdapterError(
                f"list failed for {mailbox.name}", mailbox=mailbox.name
            )
        return self.envelopes_by_mailbox.get(mailbox.name, [])

    def download_attachments(
        self, envelope: EmailEnvelope, dest_dir: Path
    ) -> list[Path]:
        self.download_calls.append(envelope.himalaya_id)
        if envelope.himalaya_id in self.download_errors:
            raise self.download_errors[envelope.himalaya_id]
        dest_dir.mkdir(parents=True, exist_ok=True)
        paths: list[Path] = []
        # Write main PDF (default content or configured bytes).
        # Default uses himalaya_id to ensure unique content per envelope.
        pdf_bytes = self.pdf_bytes_by_envelope.get(
            envelope.himalaya_id,
            f"%PDF-1.4 default-{envelope.himalaya_id}".encode(),
        )
        pdf_path = dest_dir / f"{envelope.himalaya_id}.pdf"
        pdf_path.write_bytes(pdf_bytes)
        paths.append(pdf_path)
        # Write any extra files (e.g. .png for non-PDF filter test)
        for fname, fbytes in self.extra_files.get(envelope.himalaya_id, []):
            extra_path = dest_dir / fname
            extra_path.write_bytes(fbytes)
            paths.append(extra_path)
        return paths

    def health_check(self, mailbox: MailboxConfig) -> None:
        pass  # no-op


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def settings(tmp_path: Path) -> SparkCliSettings:
    return SparkCliSettings(
        mailboxes=[
            MailboxConfig(name="boite1", email="a@gmail.com", password_source="env"),
            MailboxConfig(name="boite2", email="b@gmail.com", password_source="env"),
        ],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
    )


@pytest.fixture(autouse=True)
def init_state(settings: SparkCliSettings) -> None:
    init_db(settings.state_db_path)


# ---------------------------------------------------------------------------
# compute_sha256 and make_run_dir helpers
# ---------------------------------------------------------------------------


def test_compute_sha256_matches_hashlib(tmp_path: Path) -> None:
    known_bytes = b"hello sparkcli sha256 test"
    f = tmp_path / "test.bin"
    f.write_bytes(known_bytes)
    result = compute_sha256(f)
    expected = hashlib.sha256(known_bytes).hexdigest()
    assert result == expected


def test_make_run_dir_creates_unique_directory(tmp_path: Path) -> None:
    root = tmp_path / "spark_runs"
    _, dir1 = make_run_dir(root)
    _, dir2 = make_run_dir(root)
    assert dir1.exists()
    assert dir2.exists()
    assert dir1 != dir2


# ---------------------------------------------------------------------------
# run_pipeline tests
# ---------------------------------------------------------------------------


def test_run_pipeline_zero_envelopes(settings: SparkCliSettings, tmp_path: Path) -> None:
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []
    adapter.envelopes_by_mailbox["boite2"] = []

    result = run_pipeline(settings, adapter=adapter, run_dir_root=tmp_path / "runs")

    assert result.success is True
    assert len(result.per_mailbox) == 2
    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.envelopes_found == 0
    # State DB empty
    with sqlite3.connect(settings.state_db_path) as raw:
        count = raw.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    assert count == 0


def test_run_pipeline_filters_already_processed(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    env1 = _make_envelope("m1@x", "100", "boite1")
    env2 = _make_envelope("m2@x", "101", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1, env2]
    adapter.envelopes_by_mailbox["boite2"] = []

    # Pre-populate state with env1's message_id
    mark_downloaded(settings.state_db_path, "m1@x", "boite1", "a" * 64)

    result = run_pipeline(settings, adapter=adapter, run_dir_root=tmp_path / "runs")

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.already_processed == 1
    assert mb1.new_pdfs_downloaded == 1
    # Only env2 was downloaded — verify
    assert "100" not in adapter.download_calls
    assert "101" in adapter.download_calls


def test_run_pipeline_skips_duplicate_pdf_by_sha256(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    env1 = _make_envelope("m1@x", "100", "boite1")
    env2 = _make_envelope("m2@x", "101", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1, env2]
    adapter.envelopes_by_mailbox["boite2"] = []
    identical_bytes = b"%PDF-1.4 identical content"
    adapter.pdf_bytes_by_envelope["100"] = identical_bytes
    adapter.pdf_bytes_by_envelope["101"] = identical_bytes

    result = run_pipeline(
        settings,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "spark_runs",
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.envelopes_found == 2
    assert mb1.new_pdfs_downloaded == 1
    assert mb1.duplicate_pdfs_skipped == 1
    # State has exactly one row (the first envelope's message_id)
    with sqlite3.connect(settings.state_db_path) as raw:
        count = raw.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    assert count == 1


def test_run_pipeline_dry_run_does_not_write_state(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    env1 = _make_envelope("m1@x", "100", "boite1")
    env2 = _make_envelope("m2@x", "101", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1, env2]
    adapter.envelopes_by_mailbox["boite2"] = []

    result = run_pipeline(
        settings,
        dry_run=True,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
    )

    assert result.dry_run is True
    # No state mutations
    with sqlite3.connect(settings.state_db_path) as raw:
        count = raw.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    assert count == 0
    # PDFs were still downloaded to run_dir
    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.new_pdfs_downloaded == 2


def test_run_pipeline_filters_non_pdf_attachments(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    env1 = _make_envelope("m1@x", "100", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.envelopes_by_mailbox["boite2"] = []
    adapter.pdf_bytes_by_envelope["100"] = b"%PDF-1.4 real pdf"
    # Add a non-PDF extra file
    adapter.extra_files["100"] = [("image.png", b"\x89PNG fake")]

    result = run_pipeline(settings, adapter=adapter, run_dir_root=tmp_path / "runs")

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    # Only the PDF is counted; the .png is ignored
    assert mb1.new_pdfs_downloaded == 1
    # Only one state DB row (the PDF)
    with sqlite3.connect(settings.state_db_path) as raw:
        count = raw.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    assert count == 1


def test_run_pipeline_continues_on_per_envelope_error(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    env0 = _make_envelope("m0@x", "100", "boite1")
    env1 = _make_envelope("m1@x", "101", "boite1")
    env2 = _make_envelope("m2@x", "102", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env0, env1, env2]
    adapter.envelopes_by_mailbox["boite2"] = []
    # env1 download raises MailAdapterError
    adapter.download_errors["101"] = MailAdapterError(
        "auth error on 101", mailbox="boite1"
    )

    result = run_pipeline(settings, adapter=adapter, run_dir_root=tmp_path / "runs")

    assert result.success is True  # per-envelope errors are non-fatal
    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.errors == 1
    assert mb1.new_pdfs_downloaded == 2  # env0 and env2 succeed


def test_run_pipeline_returns_failure_on_list_error(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    adapter = FakeMailAdapter()
    adapter.list_errors.add("boite1")
    adapter.envelopes_by_mailbox["boite2"] = []

    result = run_pipeline(settings, adapter=adapter, run_dir_root=tmp_path / "runs")

    assert result.success is False
    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.errors >= 1
    # No downloads attempted for boite1
    assert not any(c in ["100", "101"] for c in adapter.download_calls)
    # boite2 was still attempted
    assert "boite2" in adapter.list_calls


def test_run_pipeline_mailbox_filter_unknown_name(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    adapter = FakeMailAdapter()

    with pytest.raises(UnknownMailboxError) as exc_info:
        run_pipeline(
            settings,
            mailbox_filter="boite99",
            adapter=adapter,
            run_dir_root=tmp_path / "runs",
        )
    assert "boite99" in str(exc_info.value)


def test_run_pipeline_mailbox_filter_restricts_scope(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []
    adapter.envelopes_by_mailbox["boite2"] = []

    result = run_pipeline(
        settings,
        mailbox_filter="boite1",
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
    )

    assert result.success is True
    # adapter.list_inbox_envelopes was called exactly once with boite1
    assert adapter.list_calls == ["boite1"]
    # per_mailbox only contains boite1
    assert len(result.per_mailbox) == 1
    assert result.per_mailbox[0].name == "boite1"

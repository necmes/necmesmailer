"""Unit tests for sparkcli.runner — pipeline orchestrator with fake MailAdapter."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from sparkcli.config import MailboxConfig, SparkCliSettings
from sparkcli.llm import InvoiceMetadata, OllamaUnavailableError
from sparkcli.mail.adapter import MailAdapter, MailAdapterError
from sparkcli.mail.types import EmailEnvelope
from sparkcli.runner import (
    MailboxRunResult,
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

    def move_to_archive(self, envelope: EmailEnvelope, folder: str) -> None:
        # Default stub — tests that exercise archive flow use RecordingMailAdapter
        if not hasattr(self, "_archive_log"):
            self._archive_log: list[tuple[str, str]] = []
        self._archive_log.append((envelope.message_id, folder))


class FakeLLMBackend:
    """Controllable LLM backend for runner unit tests.

    - metadata_for_path: dict mapping str(pdf_path) → InvoiceMetadata | None returned by analyze_invoice
    - health_check_error: if set, health_check() raises this exception
    """

    def __init__(
        self,
        metadata_for_path: dict[str, InvoiceMetadata | None] | None = None,
        health_check_error: Exception | None = None,
    ) -> None:
        self._map = metadata_for_path or {}
        self._error = health_check_error
        self.health_check_calls = 0
        self.analyze_calls: list[Path] = []

    def health_check(self) -> None:
        self.health_check_calls += 1
        if self._error is not None:
            raise self._error

    def analyze_invoice(self, pdf_path: Path) -> InvoiceMetadata | None:
        self.analyze_calls.append(pdf_path)
        return self._map.get(str(pdf_path))


def _make_invoice_metadata(
    *,
    is_invoice: bool = True,
    document_type: str = "invoice",
    company_raw: str = "Acme SAS",
    company_normalized: str = "Acme",
    invoice_date: str | None = "2026-05-12",
    raw_date: str = "2026-05-12",
    date_ambiguous: bool = False,
    confidence: float = 0.92,
    reasoning: str = "looks like an invoice",
) -> InvoiceMetadata:
    return InvoiceMetadata(
        is_invoice=is_invoice,
        document_type=document_type,
        company_raw=company_raw,
        company_normalized=company_normalized,
        invoice_date=invoice_date,
        raw_date=raw_date,
        date_ambiguous=date_ambiguous,
        confidence=confidence,
        reasoning=reasoning,
    )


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


class FakeLLMBackendAllPass(FakeLLMBackend):
    """FakeLLMBackend that returns valid metadata for ANY path (Phase 2 compat fixture)."""

    def analyze_invoice(self, pdf_path: Path) -> InvoiceMetadata | None:
        self.analyze_calls.append(pdf_path)
        return _make_invoice_metadata()


@pytest.fixture
def fake_classifier() -> FakeLLMBackendAllPass:
    """A FakeLLMBackend that succeeds health_check and returns valid metadata for any path.

    Existing Phase 2 tests use this to avoid real Ollama calls. The metadata returned
    ensures the PDF is classified (not treated as unanalyzable), which is necessary for
    new_pdfs_downloaded to increment as it did in Phase 2 tests.
    """
    return FakeLLMBackendAllPass()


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


def test_run_pipeline_zero_envelopes(
    settings: SparkCliSettings, tmp_path: Path, fake_classifier: FakeLLMBackendAllPass
) -> None:
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []
    adapter.envelopes_by_mailbox["boite2"] = []

    result = run_pipeline(
        settings, adapter=adapter, run_dir_root=tmp_path / "runs", classifier=fake_classifier
    )

    assert result.success is True
    assert len(result.per_mailbox) == 2
    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.envelopes_found == 0
    # State DB empty
    with sqlite3.connect(settings.state_db_path) as raw:
        count = raw.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    assert count == 0


def test_run_pipeline_filters_already_processed(
    settings: SparkCliSettings, tmp_path: Path, fake_classifier: FakeLLMBackendAllPass
) -> None:
    env1 = _make_envelope("m1@x", "100", "boite1")
    env2 = _make_envelope("m2@x", "101", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1, env2]
    adapter.envelopes_by_mailbox["boite2"] = []

    # Pre-populate state with env1's message_id
    mark_downloaded(settings.state_db_path, "m1@x", "boite1", "a" * 64)

    result = run_pipeline(
        settings, adapter=adapter, run_dir_root=tmp_path / "runs", classifier=fake_classifier
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.already_processed == 1
    assert mb1.new_pdfs_downloaded == 1
    # Only env2 was downloaded — verify
    assert "100" not in adapter.download_calls
    assert "101" in adapter.download_calls


def test_run_pipeline_skips_duplicate_pdf_by_sha256(
    settings: SparkCliSettings, tmp_path: Path, fake_classifier: FakeLLMBackendAllPass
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
        classifier=fake_classifier,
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
    settings: SparkCliSettings, tmp_path: Path, fake_classifier: FakeLLMBackendAllPass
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
        classifier=fake_classifier,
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
    settings: SparkCliSettings, tmp_path: Path, fake_classifier: FakeLLMBackendAllPass
) -> None:
    env1 = _make_envelope("m1@x", "100", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.envelopes_by_mailbox["boite2"] = []
    adapter.pdf_bytes_by_envelope["100"] = b"%PDF-1.4 real pdf"
    # Add a non-PDF extra file
    adapter.extra_files["100"] = [("image.png", b"\x89PNG fake")]

    result = run_pipeline(
        settings, adapter=adapter, run_dir_root=tmp_path / "runs", classifier=fake_classifier
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    # Only the PDF is counted; the .png is ignored
    assert mb1.new_pdfs_downloaded == 1
    # Only one state DB row (the PDF) — corrupt PDF → unanalyzable row
    with sqlite3.connect(settings.state_db_path) as raw:
        count = raw.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    assert count == 1


def test_run_pipeline_continues_on_per_envelope_error(
    settings: SparkCliSettings, tmp_path: Path, fake_classifier: FakeLLMBackendAllPass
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

    result = run_pipeline(
        settings, adapter=adapter, run_dir_root=tmp_path / "runs", classifier=fake_classifier
    )

    assert result.success is True  # per-envelope errors are non-fatal
    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.errors == 1
    assert mb1.new_pdfs_downloaded == 2  # env0 and env2 succeed


def test_run_pipeline_returns_failure_on_list_error(
    settings: SparkCliSettings, tmp_path: Path, fake_classifier: FakeLLMBackendAllPass
) -> None:
    adapter = FakeMailAdapter()
    adapter.list_errors.add("boite1")
    adapter.envelopes_by_mailbox["boite2"] = []

    result = run_pipeline(
        settings, adapter=adapter, run_dir_root=tmp_path / "runs", classifier=fake_classifier
    )

    assert result.success is False
    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.errors >= 1
    # No downloads attempted for boite1
    assert not any(c in ["100", "101"] for c in adapter.download_calls)
    # boite2 was still attempted
    assert "boite2" in adapter.list_calls


def test_run_pipeline_mailbox_filter_unknown_name(
    settings: SparkCliSettings, tmp_path: Path, fake_classifier: FakeLLMBackendAllPass
) -> None:
    adapter = FakeMailAdapter()

    with pytest.raises(UnknownMailboxError) as exc_info:
        run_pipeline(
            settings,
            mailbox_filter="boite99",
            adapter=adapter,
            run_dir_root=tmp_path / "runs",
            classifier=fake_classifier,
        )
    assert "boite99" in str(exc_info.value)


def test_run_pipeline_mailbox_filter_restricts_scope(
    settings: SparkCliSettings, tmp_path: Path, fake_classifier: FakeLLMBackendAllPass
) -> None:
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []
    adapter.envelopes_by_mailbox["boite2"] = []

    result = run_pipeline(
        settings,
        mailbox_filter="boite1",
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=fake_classifier,
    )

    assert result.success is True
    # adapter.list_inbox_envelopes was called exactly once with boite1
    assert adapter.list_calls == ["boite1"]
    # per_mailbox only contains boite1
    assert len(result.per_mailbox) == 1
    assert result.per_mailbox[0].name == "boite1"


# ---------------------------------------------------------------------------
# Phase 3 Plan 03-02 — pre-flight health_check + classifier injection + image-only gate
# ---------------------------------------------------------------------------


def test_run_pipeline_calls_health_check_before_listing_envelopes(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    """Success Criterion #5 — health_check fires before ANY IMAP work.

    The fake adapter raises a sentinel exception if list_inbox_envelopes is called.
    The FakeLLMBackend raises OllamaUnavailableError during health_check.
    We assert that OllamaUnavailableError propagates AND the adapter's list count == 0.
    """

    class SentinelAdapter(FakeMailAdapter):
        def list_inbox_envelopes(self, mailbox):
            self.list_calls.append(mailbox.name)
            raise AssertionError("IMAP was called before health_check failed")

    sentinel_adapter = SentinelAdapter()
    failing_classifier = FakeLLMBackend(
        health_check_error=OllamaUnavailableError("Ollama not running at http://localhost:11434")
    )

    with pytest.raises(OllamaUnavailableError):
        run_pipeline(
            settings,
            adapter=sentinel_adapter,
            run_dir_root=tmp_path / "runs",
            classifier=failing_classifier,
        )

    assert len(sentinel_adapter.list_calls) == 0, (
        "list_inbox_envelopes must NOT be called when health_check raises"
    )


def test_run_pipeline_health_check_runs_exactly_once(
    settings: SparkCliSettings, tmp_path: Path
) -> None:
    """health_check is called once per run, not once per mailbox."""
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []
    adapter.envelopes_by_mailbox["boite2"] = []
    classifier = FakeLLMBackend()

    run_pipeline(
        settings,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=classifier,
    )

    assert classifier.health_check_calls == 1


def test_run_pipeline_skips_image_only_pdf_without_calling_llm(
    settings: SparkCliSettings,
    tmp_path: Path,
    image_only_pdf: Path,
) -> None:
    """PDF-02 + Success Criterion #3: image-only PDFs never reach the LLM classifier."""
    env1 = _make_envelope("m1@x", "100", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.envelopes_by_mailbox["boite2"] = []
    # Write the image-only PDF bytes for this envelope
    adapter.pdf_bytes_by_envelope["100"] = image_only_pdf.read_bytes()
    classifier = FakeLLMBackend()

    result = run_pipeline(
        settings,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=classifier,
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.unanalyzable == 1
    assert mb1.new_pdfs_classified == 0
    assert mb1.new_pdfs_downloaded == 1
    assert classifier.analyze_calls == [], "analyze_invoice must NOT be called for image-only PDF"


def test_run_pipeline_calls_classifier_on_text_pdf(
    settings: SparkCliSettings,
    tmp_path: Path,
    text_pdf: Path,
) -> None:
    """Phase 3 injection point: text PDF reaches the classifier and populates classified list."""
    env1 = _make_envelope("m1@x", "100", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.envelopes_by_mailbox["boite2"] = []
    # The adapter writes to a subdir, so we need to capture the actual path.
    # We'll use the FakeLLMBackend all-pass variant to return metadata for any path.
    adapter.pdf_bytes_by_envelope["100"] = text_pdf.read_bytes()
    expected_md = _make_invoice_metadata()
    classifier = FakeLLMBackendAllPass()

    result = run_pipeline(
        settings,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=classifier,
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.new_pdfs_classified == 1
    assert len(mb1.classified) == 1
    classified_pdf = mb1.classified[0]
    assert classified_pdf.metadata.company_normalized == expected_md.company_normalized
    assert classified_pdf.metadata.is_invoice == expected_md.is_invoice
    assert len(classifier.analyze_calls) == 1


def test_run_pipeline_classifier_returns_none_treated_as_unanalyzable(
    settings: SparkCliSettings,
    tmp_path: Path,
    text_pdf: Path,
) -> None:
    """Backend returning None for a text PDF → status='unanalyzable' in state DB."""
    env1 = _make_envelope("m1@x", "100", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.envelopes_by_mailbox["boite2"] = []
    adapter.pdf_bytes_by_envelope["100"] = text_pdf.read_bytes()
    # FakeLLMBackend with empty map → returns None for any path
    classifier = FakeLLMBackend()

    result = run_pipeline(
        settings,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=classifier,
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.unanalyzable == 1
    assert mb1.new_pdfs_classified == 0
    # State DB row exists with status='unanalyzable'
    import sqlite3
    with sqlite3.connect(settings.state_db_path) as raw:
        row = raw.execute(
            "SELECT status FROM processed_emails WHERE message_id = ?",
            ("m1@x",),
        ).fetchone()
    assert row is not None
    assert row[0] == "unanalyzable"


def test_run_pipeline_dry_run_does_not_persist_classification(
    settings: SparkCliSettings,
    tmp_path: Path,
    text_pdf: Path,
) -> None:
    """DRY-RUN-NEVER-MUTATES extended to Phase 3: dry_run=True never calls mark_classified."""
    env1 = _make_envelope("m1@x", "100", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.envelopes_by_mailbox["boite2"] = []
    adapter.pdf_bytes_by_envelope["100"] = text_pdf.read_bytes()
    classifier = FakeLLMBackendAllPass()

    result = run_pipeline(
        settings,
        dry_run=True,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=classifier,
    )

    # State DB must have NO rows
    with sqlite3.connect(settings.state_db_path) as raw:
        count = raw.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    assert count == 0, "dry_run=True must not write to state DB"

    # But classified list is populated for CLI table rendering
    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.new_pdfs_classified == 1
    assert len(mb1.classified) == 1


def test_run_pipeline_persists_classification_via_mark_classified(
    settings: SparkCliSettings,
    tmp_path: Path,
    text_pdf: Path,
) -> None:
    """dry_run=False: mark_classified is called and DB row reflects InvoiceMetadata."""
    env1 = _make_envelope("m1@x", "100", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.envelopes_by_mailbox["boite2"] = []
    adapter.pdf_bytes_by_envelope["100"] = text_pdf.read_bytes()
    expected_md = _make_invoice_metadata(
        company_normalized="Acme Corp",
        invoice_date="2026-01-15",
        is_invoice=True,
        confidence=0.88,
    )

    class SingleMdBackend(FakeLLMBackend):
        def analyze_invoice(self, pdf_path: Path) -> InvoiceMetadata | None:
            self.analyze_calls.append(pdf_path)
            return expected_md

    classifier = SingleMdBackend()

    run_pipeline(
        settings,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=classifier,
    )

    with sqlite3.connect(settings.state_db_path) as raw:
        row = raw.execute(
            "SELECT status, company, invoice_date, is_invoice, confidence "
            "FROM processed_emails WHERE message_id = ?",
            ("m1@x",),
        ).fetchone()
    assert row is not None
    assert row[0] == "classified"
    assert row[1] == "Acme Corp"          # company_normalized
    assert row[2] == "2026-01-15"
    assert row[3] == 1                    # is_invoice=True → 1
    assert abs(row[4] - 0.88) < 1e-6


def test_mailbox_run_result_default_unanalyzable_and_classified_counters_are_zero() -> None:
    """MailboxRunResult new Phase 3 fields default to 0 / empty list."""
    mbres = MailboxRunResult(name="test")
    assert mbres.unanalyzable == 0
    assert mbres.new_pdfs_classified == 0
    assert mbres.classified == []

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
    """Phase 3 injection point: text PDF reaches the classifier and populates classified list.

    Uses dry_run=True to avoid the interactive validation gate (Phase 4 addition).
    The classified list is populated before the gate, so this test remains valid.
    """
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
        dry_run=True,  # Phase 4: skip validation gate for this Phase 3 unit test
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
    monkeypatch,
) -> None:
    """dry_run=False: mark_classified is called and DB row reflects InvoiceMetadata.

    Uses monkeypatch to reject all entries at the validation gate so the test can
    verify classification columns without the row advancing to 'archived'. The status
    will be 'rejected' (after validation gate), but company/invoice_date/confidence
    columns remain exactly as mark_classified wrote them.
    """
    from sparkcli.ui import ParsedDecision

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
    # Patch validation gate: reject all → status stays visible in DB as 'rejected',
    # while classification columns remain as written by mark_classified.
    monkeypatch.setattr(
        "sparkcli.runner.prompt_validation",
        lambda entries: ParsedDecision("reject_all"),
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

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
    assert row[0] == "rejected"  # mark_rejected called after validation gate
    assert row[1] == "Acme Corp"          # company_normalized — set by mark_classified
    assert row[2] == "2026-01-15"
    assert row[3] == 1                    # is_invoice=True → 1
    assert abs(row[4] - 0.88) < 1e-6


def test_mailbox_run_result_default_unanalyzable_and_classified_counters_are_zero() -> None:
    """MailboxRunResult new Phase 3 fields default to 0 / empty list."""
    mbres = MailboxRunResult(name="test")
    assert mbres.unanalyzable == 0
    assert mbres.new_pdfs_classified == 0
    assert mbres.classified == []


# ---------------------------------------------------------------------------
# Phase 4 Plan 04-02 — retry pass + validation gate + archive flow + dry-run guard
# ---------------------------------------------------------------------------


def _fake_envelope(message_id: str, mailbox_name: str) -> EmailEnvelope:
    """Minimal EmailEnvelope for tests that construct ClassifiedPdf manually."""
    return EmailEnvelope(
        message_id=message_id,
        himalaya_id="1",
        mailbox_name=mailbox_name,
        subject="test",
        sender_email="t@example.com",
        received_at=datetime(2026, 5, 12, tzinfo=timezone.utc),
    )


class RecordingMailAdapter(FakeMailAdapter):
    """FakeMailAdapter that records move_to_archive calls and can be configured to fail."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.archive_calls: list[tuple[str, str]] = []  # (himalaya_id, folder)
        self.archive_fail_for: set[str] = set()  # himalaya_ids that should raise

    def move_to_archive(self, envelope: EmailEnvelope, folder: str) -> None:
        self.archive_calls.append((envelope.himalaya_id, folder))
        if envelope.himalaya_id in self.archive_fail_for:
            raise MailAdapterError(
                "simulated archive failure", mailbox=envelope.mailbox_name
            )


def _seed_archive_pending(
    db_path: Path,
    *,
    message_id: str,
    mailbox_name: str,
    himalaya_id: str,
    file_path: str = "/tmp/file.pdf",
) -> None:
    """Directly insert an archived_pending row for retry-pass tests."""
    import sqlite3
    from datetime import datetime, timezone

    now = datetime.now(tz=timezone.utc).isoformat()
    with sqlite3.connect(db_path) as raw:
        raw.execute(
            """INSERT INTO processed_emails
               (message_id, mailbox_name, pdf_sha256, file_path, himalaya_id,
                status, attempts, processed_at)
               VALUES (?, ?, ?, ?, ?, 'archived_pending', 1, ?)""",
            (message_id, mailbox_name, "a" * 64, file_path, himalaya_id, now),
        )


@pytest.fixture
def settings_with_output(tmp_path: Path) -> SparkCliSettings:
    """Settings with output.root pointing into tmp_path so file writes are contained."""
    from sparkcli.config import OutputConfig

    return SparkCliSettings(
        mailboxes=[
            MailboxConfig(name="boite1", email="a@gmail.com", password_source="env"),
            MailboxConfig(name="boite2", email="b@gmail.com", password_source="env"),
        ],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )


def test_retry_pass_runs_after_healthcheck_before_fetch(monkeypatch, tmp_path: Path) -> None:
    """CRITICAL ORDER: health_check → _retry_archived_pending → list_inbox_envelopes.

    Uses a shared call_log list to record the chronological order of:
    - classifier.health_check()  (LLM pre-flight)
    - adapter.move_to_archive()  (retry pass — called for each archived_pending row)
    - adapter.list_inbox_envelopes()  (main IMAP fetch)

    Asserts that index_of(health_check) < index_of(move_to_archive) < index_of(list_inbox_envelopes).
    """
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
    )
    init_db(s.state_db_path)

    # Seed one archived_pending row so the retry pass calls move_to_archive
    _seed_archive_pending(s.state_db_path, message_id="retry@x", mailbox_name="boite1", himalaya_id="77")

    call_log: list[str] = []

    # Classifier that logs health_check calls
    class LoggingClassifier(FakeLLMBackendAllPass):
        def health_check(self) -> None:
            call_log.append("health_check")

    # Adapter that logs move_to_archive and list_inbox_envelopes
    class LoggingAdapter(RecordingMailAdapter):
        def move_to_archive(self, envelope, folder):
            call_log.append("move_to_archive")
            super().move_to_archive(envelope, folder)

        def list_inbox_envelopes(self, mailbox):
            call_log.append("list_inbox_envelopes")
            return []

    adapter = LoggingAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []

    monkeypatch.setattr("sparkcli.runner.prompt_validation", lambda entries: ParsedDecision("reject_all"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=LoggingClassifier(),
    )

    assert "health_check" in call_log, "health_check was not called"
    assert "move_to_archive" in call_log, "move_to_archive was not called (retry pass skipped?)"
    assert "list_inbox_envelopes" in call_log, "list_inbox_envelopes was not called"

    i_health = call_log.index("health_check")
    i_move = call_log.index("move_to_archive")
    i_list = call_log.index("list_inbox_envelopes")
    assert i_health < i_move < i_list, (
        f"Ordering violation: health={i_health} move_to_archive={i_move} list={i_list}. "
        f"Expected health_check < move_to_archive < list_inbox_envelopes. calls={call_log}"
    )


def test_retry_pass_calls_move_for_each_pending_row(monkeypatch, tmp_path: Path) -> None:
    """Three archived_pending rows → recording adapter sees 3 archive_calls."""
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
    )
    init_db(s.state_db_path)

    for i in range(3):
        _seed_archive_pending(
            s.state_db_path,
            message_id=f"retry{i}@x",
            mailbox_name="boite1",
            himalaya_id=str(10 + i),
        )

    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []

    monkeypatch.setattr("sparkcli.runner.prompt_validation", lambda entries: ParsedDecision("reject_all"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    assert len(adapter.archive_calls) == 3


def test_retry_pass_marks_archived_on_success(monkeypatch, tmp_path: Path) -> None:
    """Successful retry changes archived_pending row to archived."""
    from sparkcli.state import list_archive_pending
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
    )
    init_db(s.state_db_path)
    _seed_archive_pending(s.state_db_path, message_id="retry@x", mailbox_name="boite1", himalaya_id="55")

    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []

    monkeypatch.setattr("sparkcli.runner.prompt_validation", lambda entries: ParsedDecision("reject_all"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    with sqlite3.connect(s.state_db_path) as raw:
        row = raw.execute(
            "SELECT status FROM processed_emails WHERE message_id = 'retry@x'"
        ).fetchone()
    assert row is not None
    assert row[0] == "archived"


def test_retry_pass_marks_archive_pending_on_failure(monkeypatch, tmp_path: Path) -> None:
    """Retry adapter failure keeps status='archived_pending' with incremented attempts."""
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
    )
    init_db(s.state_db_path)
    _seed_archive_pending(s.state_db_path, message_id="retry@fail", mailbox_name="boite1", himalaya_id="66")

    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []
    adapter.archive_fail_for.add("66")

    monkeypatch.setattr("sparkcli.runner.prompt_validation", lambda entries: ParsedDecision("reject_all"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    with sqlite3.connect(s.state_db_path) as raw:
        row = raw.execute(
            "SELECT status, attempts FROM processed_emails WHERE message_id = 'retry@fail'"
        ).fetchone()
    assert row is not None
    assert row[0] == "archived_pending"
    assert row[1] == 2  # initial 1 → incremented to 2


def test_retry_pass_skipped_in_dry_run(monkeypatch, tmp_path: Path) -> None:
    """dry_run=True → retry pass does not call move_to_archive; statuses unchanged."""
    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
    )
    init_db(s.state_db_path)
    _seed_archive_pending(s.state_db_path, message_id="retry@dry", mailbox_name="boite1", himalaya_id="88")

    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []

    run_pipeline(
        s,
        dry_run=True,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    assert adapter.archive_calls == []  # no retry in dry_run

    with sqlite3.connect(s.state_db_path) as raw:
        row = raw.execute(
            "SELECT status FROM processed_emails WHERE message_id = 'retry@dry'"
        ).fetchone()
    assert row[0] == "archived_pending"  # unchanged


def test_mark_classified_passes_himalaya_id(monkeypatch, tmp_path: Path, text_pdf: Path) -> None:
    """mark_classified is called with himalaya_id=envelope.himalaya_id (stored in DB)."""
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
    )
    init_db(s.state_db_path)

    env1 = _make_envelope("m1@x", "999", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.pdf_bytes_by_envelope["999"] = text_pdf.read_bytes()

    monkeypatch.setattr("sparkcli.runner.prompt_validation", lambda entries: ParsedDecision("reject_all"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    with sqlite3.connect(s.state_db_path) as raw:
        row = raw.execute(
            "SELECT himalaya_id FROM processed_emails WHERE message_id = 'm1@x'"
        ).fetchone()
    assert row is not None
    assert row[0] == "999"


def test_full_pipeline_accept_all_files_and_archives(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """accept_all: 2 PDFs written to disk, 2 archive_calls, statuses='archived'."""
    from sparkcli.config import OutputConfig
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    env1 = _make_envelope("m1@x", "200", "boite1")
    env2 = _make_envelope("m2@x", "201", "boite1")
    pdf_bytes = text_pdf.read_bytes()

    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1, env2]
    adapter.pdf_bytes_by_envelope["200"] = pdf_bytes
    adapter.pdf_bytes_by_envelope["201"] = pdf_bytes + b"_extra"  # different sha

    monkeypatch.setattr("sparkcli.runner.prompt_validation", lambda entries: ParsedDecision("accept_all"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    result = run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.archived == 2
    assert len(adapter.archive_calls) == 2

    # Both statuses should be 'archived'
    with sqlite3.connect(s.state_db_path) as raw:
        statuses = [
            r[0]
            for r in raw.execute(
                "SELECT status FROM processed_emails WHERE mailbox_name='boite1'"
            )
        ]
    assert all(s == "archived" for s in statuses), f"expected all archived, got {statuses}"

    # Files written to disk
    download_files = list((tmp_path / "downloads").rglob("*.pdf"))
    assert len(download_files) == 2


def test_full_pipeline_ko_rejects_specified_ids(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """ko 2: 3 entries; entry 2 rejected, entries 1 and 3 archived."""
    from sparkcli.config import OutputConfig
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    envs = [_make_envelope(f"m{i}@x", str(300 + i), "boite1") for i in range(3)]
    pdf_bytes_list = [text_pdf.read_bytes() + bytes([i]) for i in range(3)]

    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = envs
    for i, env in enumerate(envs):
        adapter.pdf_bytes_by_envelope[env.himalaya_id] = pdf_bytes_list[i]

    # Reject entry 2 (1-indexed)
    monkeypatch.setattr(
        "sparkcli.runner.prompt_validation",
        lambda entries: ParsedDecision("reject_ids", frozenset({2})),
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    result = run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.archived == 2
    assert mb1.rejected == 1
    assert len(adapter.archive_calls) == 2

    with sqlite3.connect(s.state_db_path) as raw:
        row2 = raw.execute(
            "SELECT status FROM processed_emails WHERE message_id='m1@x'"
        ).fetchone()
    assert row2 is not None
    assert row2[0] == "rejected"


def test_full_pipeline_ko_all_marks_all_rejected(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """ko all: 0 files written, all rows marked rejected."""
    from sparkcli.config import OutputConfig
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    env1 = _make_envelope("m1@x", "400", "boite1")
    env2 = _make_envelope("m2@x", "401", "boite1")
    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1, env2]
    adapter.pdf_bytes_by_envelope["400"] = text_pdf.read_bytes()
    adapter.pdf_bytes_by_envelope["401"] = text_pdf.read_bytes() + b"_2"

    monkeypatch.setattr(
        "sparkcli.runner.prompt_validation",
        lambda entries: ParsedDecision("reject_all"),
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    result = run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.rejected == 2
    assert mb1.archived == 0
    assert adapter.archive_calls == []

    download_files = list((tmp_path / "downloads").rglob("*.pdf"))
    assert len(download_files) == 0


def test_full_pipeline_cancel_raises_user_cancelled(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """cancel: UserCancelledError raised; no files; statuses remain 'classified'."""
    from sparkcli.config import OutputConfig
    from sparkcli.runner import UserCancelledError
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    env1 = _make_envelope("m1@x", "500", "boite1")
    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.pdf_bytes_by_envelope["500"] = text_pdf.read_bytes()

    monkeypatch.setattr(
        "sparkcli.runner.prompt_validation",
        lambda entries: ParsedDecision("cancel"),
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    with pytest.raises(UserCancelledError):
        run_pipeline(
            s,
            dry_run=False,
            adapter=adapter,
            run_dir_root=tmp_path / "runs",
            classifier=FakeLLMBackendAllPass(),
        )

    # No files written
    assert not (tmp_path / "downloads").exists() or list((tmp_path / "downloads").rglob("*.pdf")) == []
    # No archive calls
    assert adapter.archive_calls == []


def test_archive_failure_keeps_file_and_marks_pending(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """Gmail move failure: file stays on disk, status='archived_pending', last_error set."""
    from sparkcli.config import OutputConfig
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    env1 = _make_envelope("m1@x", "600", "boite1")
    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.pdf_bytes_by_envelope["600"] = text_pdf.read_bytes()
    adapter.archive_fail_for.add("600")

    monkeypatch.setattr(
        "sparkcli.runner.prompt_validation",
        lambda entries: ParsedDecision("accept_all"),
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    # File was written (mark_filed happened before move_to_archive)
    download_files = list((tmp_path / "downloads").rglob("*.pdf"))
    assert len(download_files) == 1, "file must remain on disk even when Gmail archive fails"

    with sqlite3.connect(s.state_db_path) as raw:
        row = raw.execute(
            "SELECT status, file_path, last_error FROM processed_emails WHERE message_id='m1@x'"
        ).fetchone()
    assert row is not None
    assert row[0] == "archived_pending"
    assert row[1] is not None  # file_path set by mark_filed
    assert row[2] is not None  # last_error set by mark_archive_pending


def test_dry_run_skips_validation_and_archive(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """dry_run=True: no validation, no file writes, no archive calls, no state mutations."""
    from sparkcli.config import OutputConfig

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    env1 = _make_envelope("m1@x", "700", "boite1")
    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.pdf_bytes_by_envelope["700"] = text_pdf.read_bytes()
    # Don't patch sys.stdin.isatty — dry_run must skip the gate entirely

    result = run_pipeline(
        s,
        dry_run=True,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    assert result.dry_run is True
    # No archive calls
    assert adapter.archive_calls == []
    # No state mutations (no mark_classified in dry_run)
    with sqlite3.connect(s.state_db_path) as raw:
        count = raw.execute("SELECT COUNT(*) FROM processed_emails").fetchone()[0]
    assert count == 0


def test_dry_run_does_not_call_retry_pass(monkeypatch, tmp_path: Path) -> None:
    """dry_run=True: pending rows in DB but retry pass is skipped."""
    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
    )
    init_db(s.state_db_path)
    _seed_archive_pending(
        s.state_db_path, message_id="retry@dry2", mailbox_name="boite1", himalaya_id="800"
    )

    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = []

    run_pipeline(
        s,
        dry_run=True,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    assert adapter.archive_calls == []


def test_file_archive_failure_marks_error(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """FileArchiver.archive raises → status='error'; no Gmail archive attempted (write-then-archive)."""
    from sparkcli.archive import FileArchiver
    from sparkcli.config import OutputConfig
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    env1 = _make_envelope("m1@x", "900", "boite1")
    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.pdf_bytes_by_envelope["900"] = text_pdf.read_bytes()

    monkeypatch.setattr(
        "sparkcli.runner.prompt_validation",
        lambda entries: ParsedDecision("accept_all"),
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr(
        "sparkcli.runner.FileArchiver.archive",
        lambda self, src, dest_dir, stem, **kw: (_ for _ in ()).throw(RuntimeError("disk full")),
    )

    result = run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.file_errors == 1
    assert adapter.archive_calls == []  # no Gmail move attempted after file failure

    with sqlite3.connect(s.state_db_path) as raw:
        row = raw.execute(
            "SELECT status FROM processed_emails WHERE message_id='m1@x'"
        ).fetchone()
    assert row is not None
    assert row[0] == "error"


def test_mailbox_filter_with_archive_flow(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """--mailbox=boite1 limits archive flow to boite1 only (CLI-04 regression)."""
    from sparkcli.config import OutputConfig
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[
            MailboxConfig(name="boite1", email="a@gmail.com", password_source="env"),
            MailboxConfig(name="boite2", email="b@gmail.com", password_source="env"),
        ],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    env_b1 = _make_envelope("m1@x", "1000", "boite1")
    env_b2 = _make_envelope("m2@x", "1001", "boite2")
    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env_b1]
    adapter.envelopes_by_mailbox["boite2"] = [env_b2]
    adapter.pdf_bytes_by_envelope["1000"] = text_pdf.read_bytes()
    adapter.pdf_bytes_by_envelope["1001"] = text_pdf.read_bytes() + b"_b2"

    monkeypatch.setattr(
        "sparkcli.runner.prompt_validation",
        lambda entries: ParsedDecision("accept_all"),
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    run_pipeline(
        s,
        dry_run=False,
        mailbox_filter="boite1",
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    # Only boite1 envelope was processed
    himalaya_ids_archived = [h for h, _ in adapter.archive_calls]
    assert "1000" in himalaya_ids_archived
    assert "1001" not in himalaya_ids_archived


def test_gmail_archive_folder_uses_per_mailbox_value(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """MailboxConfig.gmail_archive_folder override flows to adapter.move_to_archive."""
    from sparkcli.config import MailboxConfig, OutputConfig
    from sparkcli.ui import ParsedDecision

    s = SparkCliSettings(
        mailboxes=[
            MailboxConfig(
                name="boite2",
                email="b@gmail.com",
                password_source="env",
                gmail_archive_folder="[Gmail]/Tous les messages",
            )
        ],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    env1 = _make_envelope("m1@x", "2000", "boite2")
    adapter = RecordingMailAdapter()
    adapter.envelopes_by_mailbox["boite2"] = [env1]
    adapter.pdf_bytes_by_envelope["2000"] = text_pdf.read_bytes()

    monkeypatch.setattr(
        "sparkcli.runner.prompt_validation",
        lambda entries: ParsedDecision("accept_all"),
    )
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    run_pipeline(
        s,
        dry_run=False,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    assert len(adapter.archive_calls) == 1
    _himalaya_id, folder = adapter.archive_calls[0]
    assert folder == "[Gmail]/Tous les messages"


def test_dry_run_runner_still_prints_classification_table(
    monkeypatch, tmp_path: Path, text_pdf: Path
) -> None:
    """Regression: dry_run=True still populates classified list (Phase 3 behavior preserved)."""
    from sparkcli.config import OutputConfig

    s = SparkCliSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@gmail.com", password_source="env")],
        state_db_path=tmp_path / "state.db",
        himalaya_config_path=tmp_path / "himalaya.toml",
        output=OutputConfig(root=tmp_path / "downloads"),
    )
    init_db(s.state_db_path)

    env1 = _make_envelope("m1@x", "3000", "boite1")
    adapter = FakeMailAdapter()
    adapter.envelopes_by_mailbox["boite1"] = [env1]
    adapter.pdf_bytes_by_envelope["3000"] = text_pdf.read_bytes()

    result = run_pipeline(
        s,
        dry_run=True,
        adapter=adapter,
        run_dir_root=tmp_path / "runs",
        classifier=FakeLLMBackendAllPass(),
    )

    mb1 = next(m for m in result.per_mailbox if m.name == "boite1")
    assert mb1.new_pdfs_classified == 1
    assert len(mb1.classified) == 1

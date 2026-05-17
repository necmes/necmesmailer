"""Unit tests for sparkcli.state — SQLite bootstrap."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from sparkcli.state import get_connection, init_db


def test_init_db_creates_file_and_parent_dir(tmp_path):
    db_path = tmp_path / "subdir" / "state.db"
    assert not db_path.parent.exists()
    init_db(db_path)
    assert db_path.exists()
    assert db_path.parent.is_dir()


def test_init_db_creates_schema(tmp_path):
    db_path = tmp_path / "state.db"
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    tables = [
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    ]
    conn.close()
    assert "processed_emails" in tables


def test_init_db_creates_both_indexes(tmp_path):
    db_path = tmp_path / "state.db"
    init_db(db_path)
    conn = sqlite3.connect(db_path)
    indexes = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'idx_processed_emails%'"
        )
    ]
    conn.close()
    assert "idx_processed_emails_status" in indexes
    assert "idx_processed_emails_mailbox" in indexes


def test_init_db_is_idempotent(tmp_path):
    db_path = tmp_path / "state.db"
    init_db(db_path)
    # Second call must not raise
    init_db(db_path)


def test_get_connection_commits_on_success_and_rolls_back_on_exception(tmp_path):
    db_path = tmp_path / "state.db"
    init_db(db_path)

    # Insert a row via successful context
    with get_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO processed_emails "
            "(message_id, mailbox_name, status, processed_at) "
            "VALUES (?, ?, ?, ?)",
            ("msg-1", "boite1", "pending", "2026-05-12T00:00:00Z"),
        )

    # Try to insert another row but raise inside the context — should rollback
    with pytest.raises(RuntimeError):
        with get_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO processed_emails "
                "(message_id, mailbox_name, status, processed_at) "
                "VALUES (?, ?, ?, ?)",
                ("msg-2", "boite1", "pending", "2026-05-12T00:00:00Z"),
            )
            raise RuntimeError("forced rollback")

    # Re-open and verify: msg-1 present, msg-2 absent
    conn2 = sqlite3.connect(db_path)
    rows = [r[0] for r in conn2.execute("SELECT message_id FROM processed_emails")]
    conn2.close()
    assert "msg-1" in rows
    assert "msg-2" not in rows


# ---------------------------------------------------------------------------
# Phase 2 Plan 02-02 — new helpers: is_processed, is_duplicate_pdf, mark_downloaded
# ---------------------------------------------------------------------------


def test_is_processed_returns_false_for_unknown_message_id(tmp_path: Path) -> None:
    from sparkcli.state import is_processed

    db = tmp_path / "state.db"
    init_db(db)
    assert is_processed(db, "unknown@msg.example") is False


def test_is_processed_returns_true_after_mark_downloaded(tmp_path: Path) -> None:
    from sparkcli.state import is_processed, mark_downloaded

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "abc@x", "boite1", "0" * 64)
    assert is_processed(db, "abc@x") is True


def test_is_processed_uses_parameterised_sql_no_injection(tmp_path: Path) -> None:
    from sparkcli.state import is_processed

    db = tmp_path / "state.db"
    init_db(db)
    attacker_input = "'; DROP TABLE processed_emails; --"
    assert is_processed(db, attacker_input) is False
    with sqlite3.connect(db) as raw:
        names = {
            r[0]
            for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert "processed_emails" in names


def test_is_duplicate_pdf_returns_false_for_unknown_hash(tmp_path: Path) -> None:
    from sparkcli.state import is_duplicate_pdf

    db = tmp_path / "state.db"
    init_db(db)
    assert is_duplicate_pdf(db, "a" * 64) is False


def test_is_duplicate_pdf_returns_true_after_mark_downloaded(tmp_path: Path) -> None:
    from sparkcli.state import is_duplicate_pdf, mark_downloaded

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@x", "boite1", "a" * 64)
    assert is_duplicate_pdf(db, "a" * 64) is True


def test_mark_downloaded_sets_status_downloaded(tmp_path: Path) -> None:
    from sparkcli.state import mark_downloaded

    db = tmp_path / "state.db"
    init_db(db)
    sha = "d" * 64
    mark_downloaded(db, "msg@example", "boite1", sha)
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT status, attempts, processed_at, pdf_sha256 FROM processed_emails WHERE message_id = ?",
            ("msg@example",),
        ).fetchone()
    assert row is not None
    assert row[0] == "downloaded"
    assert row[1] == 1
    assert row[2] != ""  # non-empty ISO timestamp
    assert row[3] == sha


def test_mark_downloaded_is_idempotent_on_same_message_id(tmp_path: Path) -> None:
    from sparkcli.state import mark_downloaded

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "m1", "boite1", "a" * 64)
    mark_downloaded(db, "m1", "boite1", "b" * 64)
    with sqlite3.connect(db) as raw:
        rows = list(raw.execute("SELECT message_id, pdf_sha256 FROM processed_emails"))
    assert len(rows) == 1
    assert rows[0] == ("m1", "b" * 64)


def test_mark_downloaded_persists_mailbox_name(tmp_path: Path) -> None:
    from sparkcli.state import mark_downloaded

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@example", "boite2", "e" * 64)
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT mailbox_name FROM processed_emails WHERE message_id = ?",
            ("msg@example",),
        ).fetchone()
    assert row is not None
    assert row[0] == "boite2"


# ---------------------------------------------------------------------------
# Phase 3 Plan 03-02 — new helpers: mark_classified, mark_unanalyzable + schema migration
# ---------------------------------------------------------------------------


from sparkcli.llm.types import InvoiceMetadata  # noqa: E402 (after guard imports)


def _make_metadata(
    *,
    is_invoice: bool = True,
    document_type: str = "invoice",
    company_raw: str = "Acme SAS",
    company_normalized: str = "Acme",
    invoice_date: str | None = "2026-05-12",
    raw_date: str = "2026-05-12",
    date_ambiguous: bool = False,
    confidence: float = 0.95,
    reasoning: str = "ok",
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


def test_mark_classified_inserts_all_classification_columns(tmp_path: Path) -> None:
    from sparkcli.state import mark_classified

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@example", "boite1", "a" * 64, md)
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT is_invoice, document_type, company, invoice_date, "
            "date_ambiguous, confidence, reasoning, classified_at, status "
            "FROM processed_emails WHERE message_id = ?",
            ("msg@example",),
        ).fetchone()
    assert row is not None
    assert row[0] == 1  # is_invoice=True → 1
    assert row[1] == "invoice"  # document_type
    assert row[2] == "Acme"  # company_normalized stored in company column
    assert row[3] == "2026-05-12"  # invoice_date
    assert row[4] == 0  # date_ambiguous=False → 0
    assert abs(row[5] - 0.95) < 1e-9  # confidence
    assert row[6] == "ok"  # reasoning
    assert row[7] is not None  # classified_at (ISO timestamp)
    assert row[8] == "classified"  # status


def test_mark_classified_handles_none_invoice_date(tmp_path: Path) -> None:
    from sparkcli.state import mark_classified

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata(invoice_date=None)
    mark_classified(db, "msg@none-date", "boite1", "b" * 64, md)
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT invoice_date FROM processed_emails WHERE message_id = ?",
            ("msg@none-date",),
        ).fetchone()
    assert row is not None
    assert row[0] is None


def test_mark_classified_is_idempotent(tmp_path: Path) -> None:
    from sparkcli.state import mark_classified

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@idem", "boite1", "c" * 64, md)
    mark_classified(db, "msg@idem", "boite1", "c" * 64, md)
    with sqlite3.connect(db) as raw:
        count = raw.execute(
            "SELECT COUNT(*) FROM processed_emails WHERE message_id = ?",
            ("msg@idem",),
        ).fetchone()[0]
    assert count == 1


def test_mark_classified_persists_boolean_as_integer(tmp_path: Path) -> None:
    from sparkcli.state import mark_classified

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata(is_invoice=False, date_ambiguous=True)
    mark_classified(db, "msg@bools", "boite1", "d" * 64, md)
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT is_invoice, date_ambiguous FROM processed_emails WHERE message_id = ?",
            ("msg@bools",),
        ).fetchone()
    assert row is not None
    assert row[0] == 0  # is_invoice=False → 0
    assert row[1] == 1  # date_ambiguous=True → 1


def test_mark_unanalyzable_sets_status_and_nulls_classification_columns(
    tmp_path: Path,
) -> None:
    from sparkcli.state import mark_unanalyzable

    db = tmp_path / "state.db"
    init_db(db)
    mark_unanalyzable(db, "msg@img", "boite1", "e" * 64)
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT status, is_invoice, classified_at "
            "FROM processed_emails WHERE message_id = ?",
            ("msg@img",),
        ).fetchone()
    assert row is not None
    assert row[0] == "unanalyzable"
    assert row[1] is None  # is_invoice NULL
    assert row[2] is not None  # classified_at set


def test_init_db_idempotent_on_pre_phase2_schema(tmp_path: Path) -> None:
    """Prove ALTER TABLE migration adds Phase 3 columns to a pre-existing Phase 2 DB."""
    db = tmp_path / "legacy.db"
    # Create a Phase 2 schema (no Phase 3 columns).
    phase2_schema = """
    CREATE TABLE IF NOT EXISTS processed_emails (
        message_id   TEXT PRIMARY KEY,
        mailbox_name TEXT NOT NULL,
        pdf_sha256   TEXT,
        invoice_date TEXT,
        company      TEXT,
        file_path    TEXT,
        status       TEXT NOT NULL,
        attempts     INTEGER NOT NULL DEFAULT 0,
        processed_at TEXT NOT NULL,
        last_error   TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_processed_emails_status   ON processed_emails(status);
    CREATE INDEX IF NOT EXISTS idx_processed_emails_mailbox  ON processed_emails(mailbox_name);
    """
    # Insert a legacy row to prove existing data survives.
    with sqlite3.connect(db) as raw:
        raw.executescript(phase2_schema)
        raw.execute(
            "INSERT INTO processed_emails "
            "(message_id, mailbox_name, status, attempts, processed_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("legacy@msg", "boite1", "downloaded", 1, "2026-05-12T00:00:00+00:00"),
        )
        raw.commit()

    # Run init_db — must NOT raise and must add Phase 3 columns.
    init_db(db)

    with sqlite3.connect(db) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(processed_emails)")}
        phase3_expected = {
            "is_invoice",
            "document_type",
            "date_ambiguous",
            "confidence",
            "reasoning",
            "classified_at",
        }
        missing = phase3_expected - cols
        assert not missing, f"Phase 3 columns missing after migration: {missing}"

        # Legacy row must survive.
        row = raw.execute(
            "SELECT message_id FROM processed_emails WHERE message_id = 'legacy@msg'"
        ).fetchone()
        assert row is not None, "Legacy row must survive migration"


def test_no_sql_string_concatenation_in_mark_classified(tmp_path: Path) -> None:
    """Static analysis: mark_classified must use ? placeholders, never f-string/% SQL."""
    import pathlib
    import re

    src = pathlib.Path("src/sparkcli/state.py").read_text()
    # Extract mark_classified body (from def line to next def at column 0).
    m = re.search(r"^def mark_classified.*?(?=^def |\Z)", src, re.S | re.M)
    assert m, "mark_classified function not found in state.py"
    body = m.group(0)
    # Strip comment lines to avoid false positives in docstrings.
    stripped = "\n".join(
        line for line in body.splitlines() if not line.strip().startswith("#")
    )
    # No f-string SQL injection risk.
    assert 'f"INSERT' not in stripped, "f-string SQL construction forbidden"
    assert "f'INSERT" not in stripped, "f-string SQL construction forbidden"
    # No % formatting.
    assert '" % ' not in stripped, "% format SQL construction forbidden"
    assert "' % " not in stripped, "% format SQL construction forbidden"


# ---------------------------------------------------------------------------
# Phase 4 Plan 04-02 — state.py Phase 4 migration + new helpers
# ---------------------------------------------------------------------------


def _legacy_phase3_schema() -> str:
    """Phase 3 schema without himalaya_id or archived_at columns."""
    return """
    CREATE TABLE IF NOT EXISTS processed_emails (
        message_id      TEXT PRIMARY KEY,
        mailbox_name    TEXT NOT NULL,
        pdf_sha256      TEXT,
        invoice_date    TEXT,
        company         TEXT,
        file_path       TEXT,
        is_invoice      INTEGER,
        document_type   TEXT,
        date_ambiguous  INTEGER,
        confidence      REAL,
        reasoning       TEXT,
        classified_at   TEXT,
        status          TEXT NOT NULL,
        attempts        INTEGER NOT NULL DEFAULT 0,
        processed_at    TEXT NOT NULL,
        last_error      TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_processed_emails_status   ON processed_emails(status);
    CREATE INDEX IF NOT EXISTS idx_processed_emails_mailbox  ON processed_emails(mailbox_name);
    """


def test_init_db_phase4_migration_adds_himalaya_id(tmp_path: Path) -> None:
    """init_db adds himalaya_id column to a pre-Phase-4 DB."""
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as raw:
        raw.executescript(_legacy_phase3_schema())

    init_db(db)

    with sqlite3.connect(db) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(processed_emails)")}
    assert "himalaya_id" in cols, "himalaya_id column missing after Phase 4 migration"


def test_init_db_phase4_migration_adds_archived_at(tmp_path: Path) -> None:
    """init_db adds archived_at column to a pre-Phase-4 DB."""
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as raw:
        raw.executescript(_legacy_phase3_schema())

    init_db(db)

    with sqlite3.connect(db) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(processed_emails)")}
    assert "archived_at" in cols, "archived_at column missing after Phase 4 migration"


def test_init_db_phase4_idempotent_on_pre_phase4_schema(tmp_path: Path) -> None:
    """Calling init_db twice on a Phase 3-only DB does not raise and produces both Phase 4 columns."""
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as raw:
        raw.executescript(_legacy_phase3_schema())

    # First call
    init_db(db)
    # Second call — must not raise
    init_db(db)

    with sqlite3.connect(db) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(processed_emails)")}
    assert "himalaya_id" in cols
    assert "archived_at" in cols


def test_mark_classified_persists_himalaya_id(tmp_path: Path) -> None:
    """mark_classified with himalaya_id='42' persists '42' in the DB column."""
    from sparkcli.state import mark_classified

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@hid", "boite1", "a" * 64, md, himalaya_id="42")
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT himalaya_id FROM processed_emails WHERE message_id = ?",
            ("msg@hid",),
        ).fetchone()
    assert row is not None
    assert row[0] == "42"


def test_mark_classified_himalaya_id_defaults_to_null(tmp_path: Path) -> None:
    """Calling mark_classified without himalaya_id stores NULL (backward compat)."""
    from sparkcli.state import mark_classified

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@null-hid", "boite1", "b" * 64, md)
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT himalaya_id FROM processed_emails WHERE message_id = ?",
            ("msg@null-hid",),
        ).fetchone()
    assert row is not None
    assert row[0] is None


def test_mark_filed_updates_existing_classified_row(tmp_path: Path) -> None:
    """mark_filed transitions a classified row to filed with file_path set."""
    from sparkcli.state import mark_classified, mark_filed

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@filed", "boite1", "c" * 64, md)

    dest = tmp_path / "2026-05-12 Acme.pdf"
    mark_filed(db, "msg@filed", dest)

    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT status, file_path FROM processed_emails WHERE message_id = ?",
            ("msg@filed",),
        ).fetchone()
    assert row is not None
    assert row[0] == "filed"
    assert row[1] == str(dest)


def test_mark_filed_raises_if_no_row(tmp_path: Path) -> None:
    """mark_filed on an unknown message_id raises ValueError."""
    from sparkcli.state import mark_filed

    db = tmp_path / "state.db"
    init_db(db)
    with pytest.raises(ValueError, match="mark_filed"):
        mark_filed(db, "nonexistent@msg", tmp_path / "file.pdf")


def test_mark_archived_sets_archived_at(tmp_path: Path) -> None:
    """mark_archived sets status='archived' and archived_at is not NULL."""
    from sparkcli.state import mark_archived, mark_classified, mark_filed

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@archived", "boite1", "d" * 64, md)
    mark_filed(db, "msg@archived", tmp_path / "file.pdf")
    mark_archived(db, "msg@archived")

    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT status, archived_at FROM processed_emails WHERE message_id = ?",
            ("msg@archived",),
        ).fetchone()
    assert row is not None
    assert row[0] == "archived"
    assert row[1] is not None


def test_mark_rejected_with_default_reason(tmp_path: Path) -> None:
    """mark_rejected stores 'user_rejected' in last_error by default."""
    from sparkcli.state import mark_classified, mark_rejected

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@rejected", "boite1", "e" * 64, md)
    mark_rejected(db, "msg@rejected")

    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT status, last_error FROM processed_emails WHERE message_id = ?",
            ("msg@rejected",),
        ).fetchone()
    assert row is not None
    assert row[0] == "rejected"
    assert row[1] == "user_rejected"


def test_mark_archive_pending_increments_attempts(tmp_path: Path) -> None:
    """mark_archive_pending increments attempts each call."""
    from sparkcli.state import mark_archive_pending, mark_classified, mark_filed

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@ap", "boite1", "f" * 64, md)
    mark_filed(db, "msg@ap", tmp_path / "file.pdf")

    # attempts starts at 1 (set by mark_classified)
    mark_archive_pending(db, "msg@ap", "first failure")
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT attempts FROM processed_emails WHERE message_id = ?", ("msg@ap",)
        ).fetchone()
    assert row[0] == 2  # 1 (initial) + 1

    mark_archive_pending(db, "msg@ap", "second failure")
    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT attempts FROM processed_emails WHERE message_id = ?", ("msg@ap",)
        ).fetchone()
    assert row[0] == 3  # 2 + 1


def test_mark_archive_pending_truncates_long_error(tmp_path: Path) -> None:
    """Errors longer than 500 chars are truncated to 500."""
    from sparkcli.state import mark_archive_pending, mark_classified, mark_filed

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@long-err", "boite1", "g" * 64, md)
    mark_filed(db, "msg@long-err", tmp_path / "file.pdf")
    long_error = "x" * 600
    mark_archive_pending(db, "msg@long-err", long_error)

    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT last_error FROM processed_emails WHERE message_id = ?",
            ("msg@long-err",),
        ).fetchone()
    assert row is not None
    assert len(row[0]) == 500


def test_mark_error_records_message(tmp_path: Path) -> None:
    """mark_error sets status='error' and last_error."""
    from sparkcli.state import mark_classified, mark_error

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@err", "boite1", "h" * 64, md)
    mark_error(db, "msg@err", "disk full")

    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT status, last_error FROM processed_emails WHERE message_id = ?",
            ("msg@err",),
        ).fetchone()
    assert row is not None
    assert row[0] == "error"
    assert row[1] == "disk full"


def test_list_archive_pending_filters_by_status(tmp_path: Path) -> None:
    """list_archive_pending returns only archived_pending rows."""
    from sparkcli.state import (
        list_archive_pending,
        mark_archived,
        mark_classified,
        mark_filed,
    )

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    # classified row — not in results
    mark_classified(db, "msg@cls", "boite1", "i" * 64, md, himalaya_id="10")
    # archived row — not in results
    mark_classified(db, "msg@arch", "boite1", "j" * 64, md, himalaya_id="11")
    mark_filed(db, "msg@arch", tmp_path / "f1.pdf")
    mark_archived(db, "msg@arch")
    # archived_pending row — SHOULD be in results
    mark_classified(db, "msg@ap", "boite1", "k" * 64, md, himalaya_id="12")
    mark_filed(db, "msg@ap", tmp_path / "f2.pdf")
    with sqlite3.connect(db) as raw:
        raw.execute(
            "UPDATE processed_emails SET status='archived_pending' WHERE message_id='msg@ap'"
        )

    rows = list_archive_pending(db)
    assert len(rows) == 1
    assert rows[0].message_id == "msg@ap"


def test_list_archive_pending_filters_attempts_lt_5(tmp_path: Path) -> None:
    """Rows with attempts >= 5 are excluded."""
    from sparkcli.state import list_archive_pending, mark_classified, mark_filed

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@exhausted", "boite1", "l" * 64, md, himalaya_id="20")
    mark_filed(db, "msg@exhausted", tmp_path / "file.pdf")
    # Manually set attempts=10 and status=archived_pending
    with sqlite3.connect(db) as raw:
        raw.execute(
            "UPDATE processed_emails SET status='archived_pending', attempts=10 WHERE message_id='msg@exhausted'"
        )

    rows = list_archive_pending(db)
    assert rows == []


def test_list_archive_pending_requires_himalaya_id(tmp_path: Path) -> None:
    """Rows with himalaya_id IS NULL are excluded."""
    from sparkcli.state import list_archive_pending, mark_classified, mark_filed

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    # No himalaya_id → should be excluded
    mark_classified(db, "msg@nohid", "boite1", "m" * 64, md)
    mark_filed(db, "msg@nohid", tmp_path / "file.pdf")
    with sqlite3.connect(db) as raw:
        raw.execute(
            "UPDATE processed_emails SET status='archived_pending' WHERE message_id='msg@nohid'"
        )

    rows = list_archive_pending(db)
    assert rows == []


def test_list_archive_pending_ordered_oldest_first(tmp_path: Path) -> None:
    """list_archive_pending returns oldest processed_at first."""
    from sparkcli.state import list_archive_pending, mark_classified, mark_filed

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@old", "boite1", "n" * 64, md, himalaya_id="30")
    mark_filed(db, "msg@old", tmp_path / "f1.pdf")
    mark_classified(db, "msg@new", "boite1", "o" * 64, md, himalaya_id="31")
    mark_filed(db, "msg@new", tmp_path / "f2.pdf")

    # Set different processed_at timestamps
    with sqlite3.connect(db) as raw:
        raw.execute(
            "UPDATE processed_emails SET status='archived_pending', processed_at='2026-01-01T00:00:00+00:00' WHERE message_id='msg@old'"
        )
        raw.execute(
            "UPDATE processed_emails SET status='archived_pending', processed_at='2026-06-01T00:00:00+00:00' WHERE message_id='msg@new'"
        )

    rows = list_archive_pending(db)
    assert len(rows) == 2
    assert rows[0].message_id == "msg@old"
    assert rows[1].message_id == "msg@new"


def test_no_fstring_sql_in_phase4_helpers(tmp_path: Path) -> None:
    """Static gate: new Phase 4 mark_* helpers use ? placeholders, no f-string SQL (T-04-02-01).

    The ALTER TABLE migration f-strings in init_db are intentional (column names from
    hardcoded tuples, not user input) and mirror the Phase 3 pattern — those are excluded.
    Only data-manipulation SQL (SELECT/INSERT/UPDATE/DELETE) in the mark_* helpers is checked.
    """
    import pathlib
    import re

    # Locate state.py relative to this test file
    state_file = pathlib.Path(__file__).parent.parent / "src" / "sparkcli" / "state.py"
    src = state_file.read_text()

    # Extract only the Phase 4 helpers (from mark_filed onward)
    phase4_start = src.find("def mark_filed")
    assert phase4_start != -1, "mark_filed not found in state.py"
    phase4_body = src[phase4_start:]

    # Strip comment lines
    code_lines = [
        ln for ln in phase4_body.splitlines() if not ln.lstrip().startswith("#")
    ]
    code = "\n".join(code_lines)

    # No execute(f"..." patterns in data-manipulation helpers
    match = re.search(r'execute\s*\(\s*f["\']', code)
    assert match is None, (
        f"f-string SQL found in Phase 4 helpers: {code[max(0, match.start() - 40) : match.start() + 80]!r}"
    )


# ---------------------------------------------------------------------------
# Phase 5 Plan 05-01 — state.py Phase 5 migration + Pennylane push helpers
# ---------------------------------------------------------------------------


def _legacy_phase4_schema() -> str:
    """Phase 4 schema without any Phase 5 (pushed_pennylane_*) columns."""
    return """
    CREATE TABLE IF NOT EXISTS processed_emails (
        message_id      TEXT PRIMARY KEY,
        mailbox_name    TEXT NOT NULL,
        pdf_sha256      TEXT,
        invoice_date    TEXT,
        company         TEXT,
        file_path       TEXT,
        is_invoice      INTEGER,
        document_type   TEXT,
        date_ambiguous  INTEGER,
        confidence      REAL,
        reasoning       TEXT,
        classified_at   TEXT,
        himalaya_id     TEXT,
        archived_at     TEXT,
        status          TEXT NOT NULL,
        attempts        INTEGER NOT NULL DEFAULT 0,
        processed_at    TEXT NOT NULL,
        last_error      TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_processed_emails_status   ON processed_emails(status);
    CREATE INDEX IF NOT EXISTS idx_processed_emails_mailbox  ON processed_emails(mailbox_name);
    """


def test_init_db_phase5_migration_adds_pushed_pennylane_at(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as raw:
        raw.executescript(_legacy_phase4_schema())

    init_db(db)

    with sqlite3.connect(db) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(processed_emails)")}
    assert "pushed_pennylane_at" in cols


def test_init_db_phase5_migration_adds_pennylane_attachment_id(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as raw:
        raw.executescript(_legacy_phase4_schema())

    init_db(db)

    with sqlite3.connect(db) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(processed_emails)")}
    assert "pennylane_attachment_id" in cols


def test_init_db_phase5_migration_adds_pennylane_invoice_id(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as raw:
        raw.executescript(_legacy_phase4_schema())

    init_db(db)

    with sqlite3.connect(db) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(processed_emails)")}
    assert "pennylane_invoice_id" in cols


def test_init_db_phase5_idempotent_on_pre_phase5_schema(tmp_path: Path) -> None:
    """Calling init_db twice on a Phase 4-only DB must not raise."""
    db = tmp_path / "legacy.db"
    with sqlite3.connect(db) as raw:
        raw.executescript(_legacy_phase4_schema())

    init_db(db)
    init_db(db)  # second call must not raise

    with sqlite3.connect(db) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(processed_emails)")}
    assert {
        "pushed_pennylane_at",
        "pennylane_attachment_id",
        "pennylane_invoice_id",
    }.issubset(cols)


def test_init_db_phase5_idempotent_on_fresh_install(tmp_path: Path) -> None:
    """Fresh init_db on a non-existent path also produces all Phase 5 columns."""
    db = tmp_path / "fresh.db"
    init_db(db)

    with sqlite3.connect(db) as raw:
        cols = {row[1] for row in raw.execute("PRAGMA table_info(processed_emails)")}
    assert {
        "pushed_pennylane_at",
        "pennylane_attachment_id",
        "pennylane_invoice_id",
    }.issubset(cols)


def test_mark_pushed_pennylane_sets_three_columns(tmp_path: Path) -> None:
    from sparkcli.state import mark_classified, mark_pushed_pennylane

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@pp", "boite1", "a" * 64, md)

    mark_pushed_pennylane(db, "msg@pp", 44499550208, 4431)

    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT pushed_pennylane_at, pennylane_attachment_id, pennylane_invoice_id, processed_at "
            "FROM processed_emails WHERE message_id = ?",
            ("msg@pp",),
        ).fetchone()
    assert row is not None
    pushed_at, attach_id, invoice_id, processed_at = row
    assert pushed_at is not None
    assert "T" in pushed_at  # ISO datetime
    assert attach_id == "44499550208"
    assert invoice_id == "4431"
    assert processed_at == pushed_at


def test_mark_pushed_pennylane_raises_if_no_row(tmp_path: Path) -> None:
    from sparkcli.state import mark_pushed_pennylane

    db = tmp_path / "state.db"
    init_db(db)
    with pytest.raises(ValueError, match=r"mark_pushed_pennylane.*nonexistent@msg"):
        mark_pushed_pennylane(db, "nonexistent@msg", 1, 2)


def test_mark_pushed_pennylane_pending_sets_attachment_only(tmp_path: Path) -> None:
    from sparkcli.state import mark_classified, mark_pushed_pennylane_pending

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@pending", "boite1", "b" * 64, md)

    mark_pushed_pennylane_pending(db, "msg@pending", 13245, "step 2 failed: 5xx")

    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT pushed_pennylane_at, pennylane_attachment_id, last_error "
            "FROM processed_emails WHERE message_id = ?",
            ("msg@pending",),
        ).fetchone()
    assert row is not None
    pushed_at, attach_id, last_error = row
    assert pushed_at is None
    assert attach_id == "13245"
    assert last_error == "step 2 failed: 5xx"


def test_mark_pushed_pennylane_pending_truncates_error(tmp_path: Path) -> None:
    from sparkcli.state import mark_classified, mark_pushed_pennylane_pending

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@trunc", "boite1", "c" * 64, md)

    long_error = "x" * 1000
    mark_pushed_pennylane_pending(db, "msg@trunc", 42, long_error)

    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT last_error FROM processed_emails WHERE message_id = ?",
            ("msg@trunc",),
        ).fetchone()
    assert row is not None
    assert len(row[0]) == 500


def test_mark_pushed_pennylane_pending_coalesces_attachment_id(tmp_path: Path) -> None:
    """COALESCE behavior: passing attachment_id=None on retry must preserve prior value."""
    from sparkcli.state import mark_classified, mark_pushed_pennylane_pending

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@coalesce", "boite1", "d" * 64, md)

    mark_pushed_pennylane_pending(db, "msg@coalesce", 13245, "step 2 fail")
    mark_pushed_pennylane_pending(db, "msg@coalesce", None, "another step 2 fail")

    with sqlite3.connect(db) as raw:
        row = raw.execute(
            "SELECT pennylane_attachment_id FROM processed_emails WHERE message_id = ?",
            ("msg@coalesce",),
        ).fetchone()
    assert row is not None
    assert row[0] == "13245"


def test_mark_pushed_pennylane_pending_does_not_bump_attempts(tmp_path: Path) -> None:
    """Partial step-1 success is not a failed retry — attempts stays constant."""
    from sparkcli.state import mark_classified, mark_pushed_pennylane_pending

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@attempts", "boite1", "e" * 64, md)

    with sqlite3.connect(db) as raw:
        # mark_classified sets attempts=1
        attempts_before = raw.execute(
            "SELECT attempts FROM processed_emails WHERE message_id = ?",
            ("msg@attempts",),
        ).fetchone()[0]
    assert attempts_before == 1

    mark_pushed_pennylane_pending(db, "msg@attempts", 99, "step 2 boom")

    with sqlite3.connect(db) as raw:
        attempts_after = raw.execute(
            "SELECT attempts FROM processed_emails WHERE message_id = ?",
            ("msg@attempts",),
        ).fetchone()[0]
    assert attempts_after == 1, (
        "mark_pushed_pennylane_pending must NOT increment attempts"
    )


def test_is_pushed_pennylane_returns_true_for_same_message_id(tmp_path: Path) -> None:
    """D-06 case a: same message_id, pushed → True."""
    from sparkcli.state import (
        is_pushed_pennylane,
        mark_classified,
        mark_pushed_pennylane,
    )

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@samemid", "boite1", "f" * 64, md)
    mark_pushed_pennylane(db, "msg@samemid", 1, 2)

    assert is_pushed_pennylane(db, message_id="msg@samemid") is True


def test_is_pushed_pennylane_returns_true_for_same_sha_different_msg(
    tmp_path: Path,
) -> None:
    """D-06 case b (load-bearing): cross-mail dedup via pdf_sha256."""
    from sparkcli.state import (
        is_pushed_pennylane,
        mark_classified,
        mark_pushed_pennylane,
    )

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    shared_sha = "g" * 64
    mark_classified(db, "msg@orig", "boite1", shared_sha, md)
    mark_pushed_pennylane(db, "msg@orig", 1, 2)

    # Second row, different message_id, SAME pdf_sha256
    mark_classified(db, "msg@dup", "boite2", shared_sha, md)

    assert is_pushed_pennylane(db, message_id="msg@dup", pdf_sha256=shared_sha) is True


def test_is_pushed_pennylane_returns_true_for_sha_only(tmp_path: Path) -> None:
    from sparkcli.state import (
        is_pushed_pennylane,
        mark_classified,
        mark_pushed_pennylane,
    )

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    sha = "h" * 64
    mark_classified(db, "msg@sha-only", "boite1", sha, md)
    mark_pushed_pennylane(db, "msg@sha-only", 1, 2)

    assert is_pushed_pennylane(db, message_id=None, pdf_sha256=sha) is True


def test_is_pushed_pennylane_returns_true_for_message_id_only(tmp_path: Path) -> None:
    from sparkcli.state import (
        is_pushed_pennylane,
        mark_classified,
        mark_pushed_pennylane,
    )

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@mid-only", "boite1", "i" * 64, md)
    mark_pushed_pennylane(db, "msg@mid-only", 1, 2)

    assert is_pushed_pennylane(db, message_id="msg@mid-only", pdf_sha256=None) is True


def test_is_pushed_pennylane_returns_false_for_pending_row(tmp_path: Path) -> None:
    """A pending (partial step-1) row must NOT count as pushed."""
    from sparkcli.state import (
        is_pushed_pennylane,
        mark_classified,
        mark_pushed_pennylane_pending,
    )

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@partial", "boite1", "j" * 64, md)
    mark_pushed_pennylane_pending(db, "msg@partial", 999, "step 2 failed")

    assert is_pushed_pennylane(db, message_id="msg@partial") is False


def test_is_pushed_pennylane_returns_false_for_unrelated_rows(tmp_path: Path) -> None:
    from sparkcli.state import is_pushed_pennylane, mark_classified

    db = tmp_path / "state.db"
    init_db(db)
    md = _make_metadata()
    mark_classified(db, "msg@untouched", "boite1", "k" * 64, md)

    assert is_pushed_pennylane(db, message_id="msg@untouched") is False


def test_is_pushed_pennylane_raises_when_both_args_none(tmp_path: Path) -> None:
    from sparkcli.state import is_pushed_pennylane

    db = tmp_path / "state.db"
    init_db(db)
    with pytest.raises(ValueError, match=r"at least one of"):
        is_pushed_pennylane(db, message_id=None, pdf_sha256=None)


def test_phase5_sql_uses_placeholders() -> None:
    """Source-text regression: every Phase 5 helper SQL uses ? placeholders.

    Exception: ALTER TABLE migration f-strings in init_db are intentional
    (column names from hardcoded _PHASE5_COLUMNS tuple) and mirror the Phase 3/4
    pattern — excluded.
    """
    import pathlib
    import re

    state_file = pathlib.Path(__file__).parent.parent / "src" / "sparkcli" / "state.py"
    src = state_file.read_text()

    # Extract from first Phase 5 helper onward
    phase5_start = src.find("def mark_pushed_pennylane")
    assert phase5_start != -1, "mark_pushed_pennylane not found in state.py"
    phase5_body = src[phase5_start:]

    code_lines = [
        ln for ln in phase5_body.splitlines() if not ln.lstrip().startswith("#")
    ]
    code = "\n".join(code_lines)

    match = re.search(r'execute\s*\(\s*f["\']', code)
    assert match is None, (
        f"f-string SQL found in Phase 5 helpers: "
        f"{code[max(0, match.start() - 40) : match.start() + 80]!r}"
    )
    # No % formatting in execute() either
    assert (
        "% (" not in code or "execute" not in code.split("% (")[0].split("\n")[-3:][0]
    ), "% format SQL forbidden"

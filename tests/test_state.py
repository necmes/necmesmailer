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
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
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
    rows = [
        r[0]
        for r in conn2.execute("SELECT message_id FROM processed_emails")
    ]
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
    assert row[0] == 1          # is_invoice=True → 1
    assert row[1] == "invoice"  # document_type
    assert row[2] == "Acme"     # company_normalized stored in company column
    assert row[3] == "2026-05-12"  # invoice_date
    assert row[4] == 0          # date_ambiguous=False → 0
    assert abs(row[5] - 0.95) < 1e-9  # confidence
    assert row[6] == "ok"       # reasoning
    assert row[7] is not None   # classified_at (ISO timestamp)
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
    assert row[1] is None          # is_invoice NULL
    assert row[2] is not None      # classified_at set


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
            "is_invoice", "document_type", "date_ambiguous",
            "confidence", "reasoning", "classified_at",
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

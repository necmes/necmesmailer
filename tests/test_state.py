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

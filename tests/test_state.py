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

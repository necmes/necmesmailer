"""Unit tests for necmesmailer.state — SQLite bootstrap."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from necmesmailer.state import get_connection, init_db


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
    from necmesmailer.state import is_processed

    db = tmp_path / "state.db"
    init_db(db)
    assert is_processed(db, "unknown@msg.example") is False


def test_is_processed_returns_true_after_mark_downloaded(tmp_path: Path) -> None:
    from necmesmailer.state import is_processed, mark_downloaded

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "abc@x", "boite1", "0" * 64)
    assert is_processed(db, "abc@x") is True


def test_is_processed_uses_parameterised_sql_no_injection(tmp_path: Path) -> None:
    from necmesmailer.state import is_processed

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
    from necmesmailer.state import is_duplicate_pdf

    db = tmp_path / "state.db"
    init_db(db)
    assert is_duplicate_pdf(db, "a" * 64) is False


def test_is_duplicate_pdf_returns_true_after_mark_downloaded(tmp_path: Path) -> None:
    from necmesmailer.state import is_duplicate_pdf, mark_downloaded

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@x", "boite1", "a" * 64)
    assert is_duplicate_pdf(db, "a" * 64) is True


def test_mark_downloaded_sets_status_downloaded(tmp_path: Path) -> None:
    from necmesmailer.state import mark_downloaded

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
    from necmesmailer.state import mark_downloaded

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "m1", "boite1", "a" * 64)
    mark_downloaded(db, "m1", "boite1", "b" * 64)
    with sqlite3.connect(db) as raw:
        rows = list(raw.execute("SELECT message_id, pdf_sha256 FROM processed_emails"))
    assert len(rows) == 1
    assert rows[0] == ("m1", "b" * 64)


def test_mark_downloaded_persists_mailbox_name(tmp_path: Path) -> None:
    from necmesmailer.state import mark_downloaded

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
# Earlier classification/triage helpers (mark_classified, mark_unanalyzable, etc.)
# were removed when the auto-classification pipeline was deleted. The remaining
# Phase 5 push helpers are tested below. See state.py header for context.
# ---------------------------------------------------------------------------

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
    from necmesmailer.state import mark_downloaded, mark_pushed_pennylane

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@pp", "boite1", "a" * 64)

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
    from necmesmailer.state import mark_pushed_pennylane

    db = tmp_path / "state.db"
    init_db(db)
    with pytest.raises(ValueError, match=r"mark_pushed_pennylane.*nonexistent@msg"):
        mark_pushed_pennylane(db, "nonexistent@msg", 1, 2)


def test_mark_pushed_pennylane_pending_sets_attachment_only(tmp_path: Path) -> None:
    from necmesmailer.state import mark_downloaded, mark_pushed_pennylane_pending

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@pending", "boite1", "b" * 64)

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
    from necmesmailer.state import mark_downloaded, mark_pushed_pennylane_pending

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@trunc", "boite1", "c" * 64)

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
    from necmesmailer.state import mark_downloaded, mark_pushed_pennylane_pending

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@coalesce", "boite1", "d" * 64)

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
    from necmesmailer.state import mark_downloaded, mark_pushed_pennylane_pending

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@attempts", "boite1", "e" * 64)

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
    from necmesmailer.state import (
        is_pushed_pennylane,        mark_downloaded,        mark_pushed_pennylane,
    )

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@samemid", "boite1", "f" * 64)
    mark_pushed_pennylane(db, "msg@samemid", 1, 2)

    assert is_pushed_pennylane(db, message_id="msg@samemid") is True


def test_is_pushed_pennylane_returns_true_for_same_sha_different_msg(
    tmp_path: Path,
) -> None:
    """D-06 case b (load-bearing): cross-mail dedup via pdf_sha256."""
    from necmesmailer.state import (
        is_pushed_pennylane,        mark_downloaded,        mark_pushed_pennylane,
    )

    db = tmp_path / "state.db"
    init_db(db)
    shared_sha = "g" * 64
    mark_downloaded(db, "msg@orig", "boite1", shared_sha)
    mark_pushed_pennylane(db, "msg@orig", 1, 2)

    # Second row, different message_id, SAME pdf_sha256
    mark_downloaded(db, "msg@dup", "boite2", shared_sha)

    assert is_pushed_pennylane(db, message_id="msg@dup", pdf_sha256=shared_sha) is True


def test_is_pushed_pennylane_returns_true_for_sha_only(tmp_path: Path) -> None:
    from necmesmailer.state import (
        is_pushed_pennylane,        mark_downloaded,        mark_pushed_pennylane,
    )

    db = tmp_path / "state.db"
    init_db(db)
    sha = "h" * 64
    mark_downloaded(db, "msg@sha-only", "boite1", sha)
    mark_pushed_pennylane(db, "msg@sha-only", 1, 2)

    assert is_pushed_pennylane(db, message_id=None, pdf_sha256=sha) is True


def test_is_pushed_pennylane_returns_true_for_message_id_only(tmp_path: Path) -> None:
    from necmesmailer.state import (
        is_pushed_pennylane,        mark_downloaded,        mark_pushed_pennylane,
    )

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@mid-only", "boite1", "i" * 64)
    mark_pushed_pennylane(db, "msg@mid-only", 1, 2)

    assert is_pushed_pennylane(db, message_id="msg@mid-only", pdf_sha256=None) is True


def test_is_pushed_pennylane_returns_false_for_pending_row(tmp_path: Path) -> None:
    """A pending (partial step-1) row must NOT count as pushed."""
    from necmesmailer.state import (
        is_pushed_pennylane,        mark_downloaded,        mark_pushed_pennylane_pending,
    )

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@partial", "boite1", "j" * 64)
    mark_pushed_pennylane_pending(db, "msg@partial", 999, "step 2 failed")

    assert is_pushed_pennylane(db, message_id="msg@partial") is False


def test_is_pushed_pennylane_returns_false_for_unrelated_rows(tmp_path: Path) -> None:
    from necmesmailer.state import is_pushed_pennylane, mark_downloaded

    db = tmp_path / "state.db"
    init_db(db)
    mark_downloaded(db, "msg@untouched", "boite1", "k" * 64)

    assert is_pushed_pennylane(db, message_id="msg@untouched") is False


def test_is_pushed_pennylane_raises_when_both_args_none(tmp_path: Path) -> None:
    from necmesmailer.state import is_pushed_pennylane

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

    state_file = pathlib.Path(__file__).parent.parent / "src" / "necmesmailer" / "state.py"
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

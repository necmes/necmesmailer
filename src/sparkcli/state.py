"""sparkcli SQLite state DB bootstrap — processed_emails table + indexes."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, Literal

StatusLiteral = Literal[
    "pending",
    "downloaded",  # Phase 2 — recorded after PDF download + SHA-256
    "validated",
    "archived",
    "archived_pending",
    "rejected",
    "error",
]

SCHEMA = """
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


def init_db(path: Path) -> None:
    """Create parent directory and run SCHEMA.

    Idempotent — uses CREATE TABLE/INDEX IF NOT EXISTS so repeated calls are safe.
    """
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.commit()


@contextmanager
def get_connection(path: Path) -> Iterator[sqlite3.Connection]:
    """Yield a sqlite3.Connection with row_factory=sqlite3.Row.

    Commits on success, rolls back on exception, always closes.
    """
    path = Path(path).expanduser()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def is_processed(db_path: Path, message_id: str) -> bool:
    """Return True iff an entry exists with this message_id (STATE-02)."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_emails WHERE message_id = ? LIMIT 1",
            (message_id,),
        ).fetchone()
        return row is not None


def is_duplicate_pdf(db_path: Path, sha256: str) -> bool:
    """Return True iff an entry exists with this PDF SHA-256 (STATE-03)."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM processed_emails WHERE pdf_sha256 = ? LIMIT 1",
            (sha256,),
        ).fetchone()
        return row is not None


def mark_downloaded(
    db_path: Path,
    message_id: str,
    mailbox_name: str,
    pdf_sha256: str,
) -> None:
    """Insert (or replace) a row marking the email as downloaded.

    INSERT OR REPLACE makes the operation idempotent on reruns.
    Phase 3 will update the same row with invoice_date / company / file_path
    after LLM classification and user validation.
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO processed_emails
                (message_id, mailbox_name, pdf_sha256, status, attempts, processed_at)
            VALUES (?, ?, ?, 'downloaded', 1, ?)
            """,
            (message_id, mailbox_name, pdf_sha256, now),
        )

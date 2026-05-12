"""sparkcli SQLite state DB bootstrap — processed_emails table + indexes."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Literal

StatusLiteral = Literal[
    "pending",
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

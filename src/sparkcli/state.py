"""sparkcli SQLite state DB bootstrap — processed_emails table + indexes."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Literal

if TYPE_CHECKING:
    from sparkcli.llm.types import InvoiceMetadata

StatusLiteral = Literal[
    "pending",
    "downloaded",      # Phase 2 — recorded after PDF download + SHA-256
    "classified",      # Phase 3 — LLM completed, awaiting Phase 4 user validation
    "unanalyzable",    # Phase 3 — image-only PDF, skipped pre-LLM
    "validated",
    "archived",
    "archived_pending",
    "rejected",
    "error",
]

SCHEMA = """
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

# Columns added in Phase 3 (for idempotent migration on pre-Phase-3 DBs).
_PHASE3_COLUMNS: list[tuple[str, str]] = [
    ("is_invoice", "INTEGER"),
    ("document_type", "TEXT"),
    ("date_ambiguous", "INTEGER"),
    ("confidence", "REAL"),
    ("reasoning", "TEXT"),
    ("classified_at", "TEXT"),
]


def init_db(path: Path) -> None:
    """Create parent directory and run SCHEMA.

    Idempotent — uses CREATE TABLE/INDEX IF NOT EXISTS so repeated calls are safe.
    For databases created before Phase 3, runs ALTER TABLE ADD COLUMN for each
    missing Phase 3 column (idempotent via try/except sqlite3.OperationalError).
    """
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.commit()
        # Migration: add Phase 3 columns to pre-existing DBs that lack them.
        existing_cols = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(processed_emails)"
            ).fetchall()
        }
        for col_name, col_type in _PHASE3_COLUMNS:
            if col_name not in existing_cols:
                try:
                    conn.execute(
                        f"ALTER TABLE processed_emails ADD COLUMN {col_name} {col_type}"
                    )
                    conn.commit()
                except sqlite3.OperationalError:
                    # Column already added (race condition / idempotent call) — ignore.
                    pass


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


def mark_classified(
    db_path: Path,
    message_id: str,
    mailbox_name: str,
    pdf_sha256: str,
    metadata: "InvoiceMetadata",
) -> None:
    """Insert (or replace) a row marking the email as classified by the LLM.

    Maps InvoiceMetadata fields to DB columns:
    - is_invoice       → INTEGER (1/0)
    - document_type    → TEXT
    - company          → metadata.company_normalized (company_raw NOT persisted in v1)
    - invoice_date     → metadata.invoice_date (str or NULL)
    - date_ambiguous   → INTEGER (1/0)
    - confidence       → REAL
    - reasoning        → TEXT
    - classified_at    → UTC ISO timestamp
    - status           → 'classified'

    All SQL parameters use ? placeholders — no f-string / % interpolation (T-03-02-01).
    INSERT OR REPLACE makes the operation idempotent on reruns.
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO processed_emails
                (message_id, mailbox_name, pdf_sha256,
                 is_invoice, document_type, company, invoice_date,
                 date_ambiguous, confidence, reasoning, classified_at,
                 status, attempts, processed_at)
            VALUES (?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    'classified', 1, ?)
            """,
            (
                message_id, mailbox_name, pdf_sha256,
                int(metadata.is_invoice),
                metadata.document_type,
                metadata.company_normalized,
                metadata.invoice_date,
                int(metadata.date_ambiguous),
                metadata.confidence,
                metadata.reasoning,
                now,
                now,
            ),
        )


def mark_unanalyzable(
    db_path: Path,
    message_id: str,
    mailbox_name: str,
    pdf_sha256: str,
) -> None:
    """Insert (or replace) a row marking the email PDF as unanalyzable (image-only gate).

    Records status='unanalyzable' and classified_at=now; all LLM classification
    columns remain NULL. Ensures the email is not retried on subsequent runs
    (STATE-02 idempotency).
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO processed_emails
                (message_id, mailbox_name, pdf_sha256,
                 classified_at, status, attempts, processed_at)
            VALUES (?, ?, ?,
                    ?, 'unanalyzable', 1, ?)
            """,
            (message_id, mailbox_name, pdf_sha256, now, now),
        )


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

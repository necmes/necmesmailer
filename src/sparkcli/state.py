"""sparkcli SQLite state DB bootstrap — processed_emails table + indexes."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Literal

if TYPE_CHECKING:
    from sparkcli.llm.types import InvoiceMetadata

StatusLiteral = Literal[
    "pending",
    "downloaded",  # Phase 2 — recorded after PDF download + SHA-256
    "classified",  # Phase 3 — LLM completed, awaiting Phase 4 user validation
    "unanalyzable",  # Phase 3 — image-only PDF, skipped pre-LLM
    "validated",
    "filed",  # Phase 4 — file written to disk
    "archived",  # Phase 4 — file on disk AND Gmail archived
    "archived_pending",  # Phase 4 — file on disk but Gmail move failed (will retry)
    "rejected",  # Phase 4 — user rejected at validation gate
    "error",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_emails (
    message_id              TEXT PRIMARY KEY,
    mailbox_name            TEXT NOT NULL,
    pdf_sha256              TEXT,
    invoice_date            TEXT,
    company                 TEXT,
    file_path               TEXT,
    is_invoice              INTEGER,
    document_type           TEXT,
    date_ambiguous          INTEGER,
    confidence              REAL,
    reasoning               TEXT,
    classified_at           TEXT,
    himalaya_id             TEXT,
    archived_at             TEXT,
    status                  TEXT NOT NULL,
    attempts                INTEGER NOT NULL DEFAULT 0,
    processed_at            TEXT NOT NULL,
    last_error              TEXT,
    pushed_pennylane_at     TEXT,
    pennylane_attachment_id TEXT,
    pennylane_invoice_id    TEXT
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

# Columns added in Phase 4 (for idempotent migration on pre-Phase-4 DBs).
_PHASE4_COLUMNS: list[tuple[str, str]] = [
    ("himalaya_id", "TEXT"),
    ("archived_at", "TEXT"),
]

# Columns added in Phase 5 (for idempotent migration on pre-Phase-5 DBs).
# Column NAMES are LITERALS — never user input — so the ALTER TABLE f-string
# below is safe (T-05-01-03 mitigation).
_PHASE5_COLUMNS: list[tuple[str, str]] = [
    ("pushed_pennylane_at", "TEXT"),
    ("pennylane_attachment_id", "TEXT"),
    ("pennylane_invoice_id", "TEXT"),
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
            for row in conn.execute("PRAGMA table_info(processed_emails)").fetchall()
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
        # Migration: add Phase 4 columns to pre-existing DBs that lack them.
        # Re-read existing_cols to account for Phase 3 migration above.
        existing_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(processed_emails)").fetchall()
        }
        for col_name, col_type in _PHASE4_COLUMNS:
            if col_name not in existing_cols:
                try:
                    conn.execute(
                        f"ALTER TABLE processed_emails ADD COLUMN {col_name} {col_type}"
                    )
                    conn.commit()
                except sqlite3.OperationalError:
                    # Column already added (race condition / idempotent call) — ignore.
                    pass
        # Migration: add Phase 5 columns to pre-existing DBs that lack them.
        # Re-read existing_cols to account for Phase 4 migration above.
        existing_cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(processed_emails)").fetchall()
        }
        for col_name, col_type in _PHASE5_COLUMNS:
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
    himalaya_id: str | None = None,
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
    - himalaya_id      → IMAP UID used by himalaya message move (Phase 4)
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
                 himalaya_id,
                 status, attempts, processed_at)
            VALUES (?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?,
                    'classified', 1, ?)
            """,
            (
                message_id,
                mailbox_name,
                pdf_sha256,
                int(metadata.is_invoice),
                metadata.document_type,
                metadata.company_normalized,
                metadata.invoice_date,
                int(metadata.date_ambiguous),
                metadata.confidence,
                metadata.reasoning,
                now,
                himalaya_id,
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


# ---------------------------------------------------------------------------
# Phase 4: ArchivePendingRow + new mark_* helpers + list_archive_pending
# ---------------------------------------------------------------------------


@dataclass
class ArchivePendingRow:
    """One row from list_archive_pending — used by the retry pass in runner.py."""

    message_id: str
    mailbox_name: str
    himalaya_id: str | None
    file_path: str | None
    attempts: int
    last_error: str | None


def mark_filed(db_path: Path, message_id: str, file_path: Path) -> None:
    """Set status='filed' and file_path=str(file_path).

    The row must already exist (created by mark_classified). Raises ValueError
    if no row exists — this indicates a programming error in the call site.

    All SQL uses ? placeholders (T-04-02-01).
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        cur = conn.execute(
            "UPDATE processed_emails SET status=?, file_path=?, processed_at=? WHERE message_id=?",
            ("filed", str(file_path), now, message_id),
        )
        if cur.rowcount == 0:
            raise ValueError(f"mark_filed: no row for message_id={message_id!r}")


def mark_archived(db_path: Path, message_id: str) -> None:
    """Terminal state: file on disk AND email archived in Gmail.

    Sets status='archived' and archived_at=now.
    All SQL uses ? placeholders (T-04-02-01).
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE processed_emails SET status=?, archived_at=?, processed_at=? WHERE message_id=?",
            ("archived", now, now, message_id),
        )


def mark_rejected(
    db_path: Path, message_id: str, reason: str = "user_rejected"
) -> None:
    """Set status='rejected' with a reason stored in last_error.

    All SQL uses ? placeholders (T-04-02-01).
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE processed_emails SET status=?, last_error=?, processed_at=? WHERE message_id=?",
            ("rejected", reason[:500], now, message_id),
        )


def mark_archive_pending(db_path: Path, message_id: str, error: str) -> None:
    """File is on disk but Gmail move failed — will retry next run.

    Increments attempts counter. Error truncated to 500 chars to avoid DoS.
    All SQL uses ? placeholders (T-04-02-01).
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE processed_emails SET status=?, last_error=?, attempts=attempts+1, processed_at=? WHERE message_id=?",
            ("archived_pending", error[:500], now, message_id),
        )


def mark_error(db_path: Path, message_id: str, error: str) -> None:
    """Mark row as error (file archive failure, unrecoverable).

    All SQL uses ? placeholders (T-04-02-01).
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE processed_emails SET status=?, last_error=?, processed_at=? WHERE message_id=?",
            ("error", error[:500], now, message_id),
        )


# ---------------------------------------------------------------------------
# Phase 5: Pennylane push helpers (STATE-04, D-06, D-15, D-16)
# ---------------------------------------------------------------------------


def mark_pushed_pennylane(
    db_path: Path,
    message_id: str,
    attachment_id: int,
    invoice_id: int,
) -> None:
    """Set ``pushed_pennylane_at`` and record both Pennylane IDs (STATE-04, D-15).

    Row MUST already exist (created by ``mark_classified`` / ``mark_downloaded``).
    Raises ValueError if no row matches — this indicates a programming error in
    the caller (the TUI must always classify+download before pushing).

    All SQL uses ? placeholders (T-04-02-01).
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    with get_connection(db_path) as conn:
        cur = conn.execute(
            """
            UPDATE processed_emails SET
                pushed_pennylane_at = ?,
                pennylane_attachment_id = ?,
                pennylane_invoice_id = ?,
                processed_at = ?
            WHERE message_id = ?
            """,
            (now, str(attachment_id), str(invoice_id), now, message_id),
        )
        if cur.rowcount == 0:
            raise ValueError(
                f"mark_pushed_pennylane: no row for message_id={message_id!r}"
            )


def mark_pushed_pennylane_pending(
    db_path: Path,
    message_id: str,
    attachment_id: int | None,
    error: str,
) -> None:
    """Persist a partial-failure: attachment_id may be set (step 1 ok, step 2 failed)
    so the next push attempt can skip the upload and retry only the import (D-15).

    Does NOT bump ``attempts`` — a partial step-1 success is not a failed retry.
    Uses COALESCE so passing ``attachment_id=None`` on a subsequent failure does
    NOT clobber the prior successful step-1 attachment_id.

    All SQL uses ? placeholders (T-04-02-01). Error truncated to 500 chars
    (T-04-02-05 / T-05-01-06).
    """
    now = datetime.now(tz=timezone.utc).isoformat()
    attach_param = str(attachment_id) if attachment_id is not None else None
    with get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE processed_emails SET
                pennylane_attachment_id = COALESCE(?, pennylane_attachment_id),
                last_error = ?,
                processed_at = ?
            WHERE message_id = ?
            """,
            (attach_param, error[:500], now, message_id),
        )


def is_pushed_pennylane(
    db_path: Path,
    *,
    message_id: str | None = None,
    pdf_sha256: str | None = None,
) -> bool:
    """Return True iff a row with ``pushed_pennylane_at IS NOT NULL`` matches
    either ``message_id`` OR ``pdf_sha256`` (D-06 cross-mail dedup — the same
    PDF received on multiple emails should still not double-push).

    Caller passes one or both; at least one MUST be non-None.

    All SQL uses ? placeholders (T-04-02-01). The OR clause is built from a
    fixed set of column-name LITERALS — never user input — so no SQL injection
    surface (T-05-01-04).
    """
    if message_id is None and pdf_sha256 is None:
        raise ValueError("at least one of message_id or pdf_sha256 must be provided")
    clauses: list[str] = []
    params: list[str] = []
    if message_id is not None:
        clauses.append("message_id = ?")
        params.append(message_id)
    if pdf_sha256 is not None:
        clauses.append("pdf_sha256 = ?")
        params.append(pdf_sha256)
    # Column names in the WHERE clause are static literals from the fixed
    # `clauses` list above (T-05-01-04). User-supplied data flows only through ? placeholders.
    sql = (
        "SELECT 1 FROM processed_emails "
        f"WHERE ({' OR '.join(clauses)}) AND pushed_pennylane_at IS NOT NULL LIMIT 1"
    )
    with get_connection(db_path) as conn:
        row = conn.execute(sql, params).fetchone()
        return row is not None


def list_archive_pending(db_path: Path) -> list[ArchivePendingRow]:
    """Return archived_pending rows that still have retry budget (attempts < 5)
    and a himalaya_id. Order: processed_at ASC (oldest first).

    Threat T-04-02-05: attempts < 5 cap prevents chronic-failure DoS.
    All SQL uses ? placeholders (T-04-02-01).
    """
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT message_id, mailbox_name, himalaya_id, file_path, attempts, last_error
            FROM processed_emails
            WHERE status = ?
              AND himalaya_id IS NOT NULL
              AND attempts < 5
            ORDER BY processed_at ASC
            """,
            ("archived_pending",),
        ).fetchall()
        return [
            ArchivePendingRow(
                message_id=r["message_id"],
                mailbox_name=r["mailbox_name"],
                himalaya_id=r["himalaya_id"],
                file_path=r["file_path"],
                attempts=r["attempts"],
                last_error=r["last_error"],
            )
            for r in rows
        ]

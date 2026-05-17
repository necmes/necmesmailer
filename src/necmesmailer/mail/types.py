"""Pydantic models for mail envelopes and downloaded attachments."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, field_validator


class AttachmentInfo(BaseModel):
    """Metadata about a downloaded attachment file."""

    filename: str
    local_path: Path
    mime_type: str  # e.g. "application/pdf"
    size_bytes: int
    sha256: str  # hex digest, 64 chars


class EmailEnvelope(BaseModel):
    """Parsed envelope from himalaya envelope list --output json, enriched with adapter context.

    Two ID fields:
    - message_id: RFC 5322 Message-ID header — stable, global, use as state DB key (STATE-02).
    - himalaya_id: IMAP UID from himalaya 'id' field — per-mailbox, use ONLY for himalaya CLI
      calls within the same run.
    """

    message_id: str
    himalaya_id: str
    mailbox_name: str
    subject: str
    sender_email: str
    sender_name: str | None = None
    received_at: datetime
    has_attachment: bool = (
        True  # always True after MAIL-02 filter; kept for completeness
    )
    # Number of attachments detected via `himalaya message read` (counted from
    # the `<#part type=... filename=...>` markers in the rendered output).
    # None when not yet fetched; 0 when fetched and the email has no attachments.
    attachment_count: int | None = None
    attachments: list[AttachmentInfo] = []

    @field_validator("message_id", mode="before")
    @classmethod
    def strip_angle_brackets(cls, v: object) -> str:
        """Strip surrounding `<>` from RFC 5322 Message-ID (Pitfall 5)."""
        s = str(v).strip()
        if s.startswith("<") and s.endswith(">"):
            return s[1:-1].strip()
        return s

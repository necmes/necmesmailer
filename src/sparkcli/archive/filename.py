"""sparkcli archive — filename construction (NAME-01, NAME-02, NAME-04)."""

from __future__ import annotations

import re
import unicodedata
from datetime import date

from dateutil.parser import parse as dateutil_parse

from sparkcli.llm.types import InvoiceMetadata
from sparkcli.mail.types import EmailEnvelope

_FORBIDDEN_CHARS = re.compile(r'[/:\\*?"<>|\x00]')
_MAX_COMPANY_BYTES = 235  # 255 APFS limit - 11 date prefix - 9 " (NN).pdf" suffix


def sanitize_company(name: str) -> str:
    """NFC-normalize, strip forbidden filesystem chars, collapse whitespace,
    strip leading/trailing dots and dashes, truncate to 235 UTF-8 bytes.

    Returns empty string for empty input — caller decides the 'Unknown' fallback.
    """
    if not name:
        return ""
    name = unicodedata.normalize("NFC", name)
    name = _FORBIDDEN_CHARS.sub("_", name)
    name = name.strip().strip(".").strip("-").strip()
    name = re.sub(r"\s+", " ", name)
    encoded = name.encode("utf-8")
    if len(encoded) > _MAX_COMPANY_BYTES:
        # Safe truncation on UTF-8 boundary — ignore means we discard the
        # partial multi-byte character at the cut point.
        truncated = encoded[:_MAX_COMPANY_BYTES].decode("utf-8", errors="ignore").rstrip()
        return truncated
    return name


def parse_invoice_date(invoice_date: str | None, received_at: date) -> tuple[date, bool]:
    """Return (parsed_date, used_fallback).

    Resolution order:
    1. ISO fromisoformat (primary — LLM should emit ISO dates)
    2. dateutil.parser.parse (fallback for non-ISO LLM output)
    3. received_at (email date fallback when all parsing fails or date is None)

    used_fallback=True means the invoice_date was None, empty, or failed to parse.
    """
    if invoice_date:
        try:
            return date.fromisoformat(invoice_date), False
        except ValueError:
            pass
        try:
            return dateutil_parse(invoice_date).date(), True
        except Exception:
            pass
    return received_at, True


def build_filename(metadata: InvoiceMetadata, envelope: EmailEnvelope) -> tuple[str, bool]:
    """Return (stem_without_extension, used_fallback_date).

    stem format: 'YYYY-MM-DD COMPANY'
    used_fallback_date=True means invoice_date was absent/unparseable (warn in UI).
    """
    parsed, fallback = parse_invoice_date(metadata.invoice_date, envelope.received_at.date())
    company = metadata.company_normalized or metadata.company_raw or "Unknown"
    company = sanitize_company(company) or "Unknown"
    stem = f"{parsed.isoformat()} {company}"
    return stem, fallback

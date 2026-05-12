"""Unit tests for sparkcli.archive.filename — sanitize_company, parse_invoice_date, build_filename.

Requirements: NAME-01, NAME-02
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from sparkcli.archive.filename import (
    build_filename,
    parse_invoice_date,
    sanitize_company,
)
from sparkcli.llm.types import InvoiceMetadata
from sparkcli.mail.types import AttachmentInfo, EmailEnvelope

# ---- Shared helpers -------------------------------------------------------

VALID_META: dict = {
    "is_invoice": True,
    "document_type": "invoice",
    "company_raw": "Acme SAS",
    "company_normalized": "Acme Corp",
    "invoice_date": "2026-05-12",
    "raw_date": "12/05/2026",
    "date_ambiguous": False,
    "confidence": 0.95,
    "reasoning": "Invoice detected.",
}

VALID_ENVELOPE: dict = {
    "message_id": "msg-001@example.com",
    "himalaya_id": "42",
    "mailbox_name": "boite1",
    "subject": "Facture",
    "sender_email": "billing@acme.com",
    "sender_name": "Acme Billing",
    "received_at": datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc),
    "has_attachment": True,
    "attachments": [],
}


def _meta(**kwargs) -> InvoiceMetadata:
    return InvoiceMetadata(**{**VALID_META, **kwargs})


def _envelope(**kwargs) -> EmailEnvelope:
    return EmailEnvelope(**{**VALID_ENVELOPE, **kwargs})


# ---- sanitize_company tests -----------------------------------------------


def test_sanitize_preserves_unicode_nfc():
    """NFC-normalized accented company names must pass through unchanged."""
    result = sanitize_company("Société Générale SAS")
    assert result == "Société Générale SAS"
    # UTF-8 encoding must be valid NFC
    import unicodedata
    assert unicodedata.is_normalized("NFC", result)


def test_sanitize_replaces_forbidden_chars():
    """All forbidden filesystem chars must be replaced with underscore."""
    result = sanitize_company("Foo/Bar:Baz")
    assert result == "Foo_Bar_Baz"


def test_sanitize_replaces_all_forbidden_char_set():
    """All 9 forbidden chars replaced: / : \\ * ? \" < > |"""
    result = sanitize_company('a"b<c>d|e\\f*g?h')
    assert result == "a_b_c_d_e_f_g_h"


def test_sanitize_replaces_null_byte():
    """Null byte (\\x00) must be replaced with underscore."""
    result = sanitize_company("a\x00b")
    assert result == "a_b"


def test_sanitize_strips_leading_dots_dashes_whitespace():
    """Leading dots, dashes, and surrounding whitespace must be stripped."""
    result = sanitize_company("  .--Test--.  ")
    assert result == "Test"


def test_sanitize_collapses_multi_whitespace():
    """Multiple consecutive spaces must collapse to a single space."""
    result = sanitize_company("a   b    c")
    assert result == "a b c"


def test_sanitize_path_traversal_chars_neutralized():
    """Path traversal input must not produce any '/' in output."""
    result = sanitize_company("../etc/passwd")
    assert "/" not in result
    # The . stripping only strips leading/trailing dots
    # Internal dots are fine (they're not forbidden chars)
    # The slashes become underscores
    assert "_" in result or result  # just no slash


def test_sanitize_truncates_to_235_utf8_bytes():
    """Long ASCII string must be truncated to <= 235 UTF-8 bytes."""
    result = sanitize_company("A" * 300)
    assert len(result.encode("utf-8")) <= 235


def test_sanitize_multibyte_truncation_safe():
    """Multi-byte UTF-8 truncation must not produce invalid UTF-8."""
    # "é" is 2 bytes in UTF-8; 200 repetitions = 400 bytes > 235
    result = sanitize_company("éé" * 200)
    encoded = result.encode("utf-8")
    assert len(encoded) <= 235
    # Must still be valid UTF-8 (decodable)
    encoded.decode("utf-8")


def test_sanitize_empty_string_returns_empty():
    """Empty string input must return empty string (caller decides 'Unknown' fallback)."""
    result = sanitize_company("")
    assert result == ""


# ---- parse_invoice_date tests ---------------------------------------------


def test_parse_iso_date_succeeds():
    """ISO 8601 date string must parse correctly with used_fallback=False."""
    d, fallback = parse_invoice_date("2026-05-12", date(2026, 1, 1))
    assert d == date(2026, 5, 12)
    assert fallback is False


def test_parse_none_uses_fallback():
    """None invoice_date must use received_at fallback with used_fallback=True."""
    received = date(2026, 1, 1)
    d, fallback = parse_invoice_date(None, received)
    assert d == received
    assert fallback is True


def test_parse_non_iso_uses_dateutil_with_fallback_flag():
    """Non-ISO date string must attempt dateutil parse, return used_fallback=True."""
    d, fallback = parse_invoice_date("05/06/2026", date(2026, 1, 1))
    # dateutil will parse this to some date (month ambiguous but a date is returned)
    assert isinstance(d, date)
    assert fallback is True


def test_parse_garbage_falls_back_to_received_at():
    """Unparseable garbage date must fall back to received_at with used_fallback=True."""
    received = date(2026, 1, 1)
    d, fallback = parse_invoice_date("garbage-not-a-date", received)
    assert d == received
    assert fallback is True


def test_parse_empty_string_treated_as_none():
    """Empty string must be treated as None and fall back to received_at."""
    received = date(2026, 1, 1)
    d, fallback = parse_invoice_date("", received)
    assert d == received
    assert fallback is True


# ---- build_filename tests -------------------------------------------------


def test_build_filename_happy_path():
    """ISO invoice_date + company_normalized → stem with used_fallback=False."""
    meta = _meta(invoice_date="2026-05-12", company_normalized="Acme Corp")
    envelope = _envelope()
    stem, fallback = build_filename(meta, envelope)
    assert stem == "2026-05-12 Acme Corp"
    assert fallback is False


def test_build_filename_fallback_path():
    """None invoice_date → stem uses envelope.received_at.date(), used_fallback=True."""
    meta = _meta(invoice_date=None, company_normalized="Acme Corp")
    envelope = _envelope(received_at=datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc))
    stem, fallback = build_filename(meta, envelope)
    assert stem.startswith("2026-03-15 ")
    assert fallback is True


def test_build_filename_empty_company_falls_back_to_unknown():
    """Empty company_normalized AND company_raw → stem contains 'Unknown'."""
    meta = _meta(
        invoice_date="2026-05-12",
        company_normalized="",
        company_raw="",
    )
    envelope = _envelope()
    stem, fallback = build_filename(meta, envelope)
    assert "Unknown" in stem


def test_build_filename_company_with_slash_sanitized():
    """Company name containing '/' must be sanitized in the stem."""
    meta = _meta(
        invoice_date="2026-05-12",
        company_normalized="Foo/Bar Corp",
    )
    envelope = _envelope()
    stem, _ = build_filename(meta, envelope)
    assert "/" not in stem
    assert "_" in stem or "Foo" in stem

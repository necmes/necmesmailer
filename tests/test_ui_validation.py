"""Unit tests for sparkcli.ui.validation — parse_decision, render_table, prompt_validation.

Requirements: UI-01, UI-02, UI-03
"""

from __future__ import annotations

from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import pytest
import typer

from sparkcli.llm.types import InvoiceMetadata
from sparkcli.mail.types import EmailEnvelope
from sparkcli.ui.validation import (
    ParsedDecision,
    ValidationEntry,
    parse_decision,
    prompt_validation,
    render_table,
)

# ---- Shared helpers -------------------------------------------------------

_VALID_META: dict = {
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

_VALID_ENVELOPE: dict = {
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


def _make_meta(**kwargs) -> InvoiceMetadata:
    return InvoiceMetadata(**{**_VALID_META, **kwargs})


def _make_envelope(**kwargs) -> EmailEnvelope:
    return EmailEnvelope(**{**_VALID_ENVELOPE, **kwargs})


def _make_entry(**kwargs) -> ValidationEntry:
    """Build a minimal ValidationEntry for tests."""
    meta_kwargs = {k: v for k, v in kwargs.items() if k in _VALID_META}
    entry_kwargs = {k: v for k, v in kwargs.items() if k not in _VALID_META}
    return ValidationEntry(
        envelope=_make_envelope(),
        metadata=_make_meta(**meta_kwargs),
        pdf_path=Path("/tmp/invoice.pdf"),
        dest_path=entry_kwargs.get("dest_path", Path("/tmp/dest/2026-05-12 Acme Corp.pdf")),
        used_fallback_date=entry_kwargs.get("used_fallback_date", False),
    )


# ---- parse_decision tests — all branches ---------------------------------


def test_parse_empty_returns_none():
    """Empty input must return None (re-prompt signal)."""
    assert parse_decision("", n=3) is None


def test_parse_whitespace_only_returns_none():
    """Whitespace-only input must return None (re-prompt signal)."""
    assert parse_decision("   ", n=3) is None


def test_parse_ok_accepts_all():
    """'ok' must return accept_all action."""
    result = parse_decision("ok", n=3)
    assert result is not None
    assert result.action == "accept_all"


def test_parse_OK_uppercase_accepts_all():
    """'OK' (uppercase) must be case-insensitively parsed to accept_all."""
    result = parse_decision("OK", n=3)
    assert result is not None
    assert result.action == "accept_all"


def test_parse_ok_with_whitespace():
    """'Ok ' (trailing whitespace) must parse to accept_all."""
    result = parse_decision("Ok ", n=3)
    assert result is not None
    assert result.action == "accept_all"


def test_parse_ko_all_rejects_all():
    """'ko all' must return reject_all action."""
    result = parse_decision("ko all", n=3)
    assert result is not None
    assert result.action == "reject_all"


def test_parse_KO_ALL_uppercase():
    """'KO ALL' must be case-insensitively parsed to reject_all."""
    result = parse_decision("KO ALL", n=3)
    assert result is not None
    assert result.action == "reject_all"


def test_parse_ko_space_separated_ids():
    """'ko 1 2 3' must parse to reject_ids with frozenset({1,2,3})."""
    result = parse_decision("ko 1 2 3", n=3)
    assert result is not None
    assert result.action == "reject_ids"
    assert result.reject_ids == frozenset({1, 2, 3})


def test_parse_ko_comma_separated_ids():
    """'KO 1,2,3' must parse to reject_ids with frozenset({1,2,3})."""
    result = parse_decision("KO 1,2,3", n=3)
    assert result is not None
    assert result.action == "reject_ids"
    assert result.reject_ids == frozenset({1, 2, 3})


def test_parse_ko_mixed_separators():
    """'ko 1, 2, 3' (comma+space) must parse correctly."""
    result = parse_decision("ko 1, 2, 3", n=3)
    assert result is not None
    assert result.action == "reject_ids"
    assert result.reject_ids == frozenset({1, 2, 3})


def test_parse_ko_dedup_silent():
    """'ko 3 3 1' must deduplicate silently to frozenset({1,3})."""
    result = parse_decision("ko 3 3 1", n=3)
    assert result is not None
    assert result.action == "reject_ids"
    assert result.reject_ids == frozenset({1, 3})


def test_parse_ko_out_of_range_high_returns_none():
    """'ko 5' with n=3 must return None (OOB — re-prompt)."""
    assert parse_decision("ko 5", n=3) is None


def test_parse_ko_zero_returns_none():
    """'ko 0' must return None (IDs are 1-indexed, 0 is OOB)."""
    assert parse_decision("ko 0", n=3) is None


def test_parse_ko_non_integer_returns_none():
    """'ko abc' must return None (non-integer ID — re-prompt)."""
    assert parse_decision("ko abc", n=3) is None


def test_parse_ko_bare_no_ids_returns_none():
    """'ko' with no ID arguments must return None (invalid — re-prompt)."""
    assert parse_decision("ko", n=3) is None


def test_parse_cancel():
    """'cancel' must return cancel action."""
    result = parse_decision("cancel", n=3)
    assert result is not None
    assert result.action == "cancel"


def test_parse_quit_alias():
    """'quit' must return cancel action."""
    result = parse_decision("quit", n=3)
    assert result is not None
    assert result.action == "cancel"


def test_parse_q_alias():
    """'q' must return cancel action."""
    result = parse_decision("q", n=3)
    assert result is not None
    assert result.action == "cancel"


def test_parse_unrecognized_returns_none():
    """Unrecognized input must return None (re-prompt)."""
    assert parse_decision("foobar", n=3) is None


# ---- prompt_validation tests -------------------------------------------------


def test_prompt_raises_exit3_when_not_tty(monkeypatch):
    """prompt_validation raises typer.Exit(3) when stdin is not a TTY."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    entries = [_make_entry()]
    with pytest.raises(typer.Exit) as exc_info:
        prompt_validation(entries)
    assert exc_info.value.exit_code == 3


def test_prompt_returns_accept_all_on_ok(monkeypatch):
    """When TTY + first input is 'ok', returns ParsedDecision(action='accept_all')."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("typer.prompt", lambda *a, **kw: "ok")
    entries = [_make_entry()]
    with patch("sparkcli.ui.validation.render_table"):
        result = prompt_validation(entries)
    assert result.action == "accept_all"


def test_prompt_retries_on_invalid(monkeypatch):
    """When TTY + first input invalid, second 'ok': returns accept_all; prompt called twice."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    responses = iter(["garbage", "ok"])
    monkeypatch.setattr("typer.prompt", lambda *a, **kw: next(responses))
    entries = [_make_entry()]
    with patch("sparkcli.ui.validation.render_table"):
        result = prompt_validation(entries)
    assert result.action == "accept_all"


def test_prompt_exits_after_3_invalid(monkeypatch):
    """When TTY + all inputs invalid: raises typer.Exit(1) after 3 attempts."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("typer.prompt", lambda *a, **kw: "garbage")
    entries = [_make_entry()]
    with patch("sparkcli.ui.validation.render_table"):
        with pytest.raises(typer.Exit) as exc_info:
            prompt_validation(entries)
    assert exc_info.value.exit_code == 1


def test_prompt_abort_becomes_exit3(monkeypatch):
    """When typer.prompt raises typer.Abort (Ctrl-C): raises typer.Exit(3)."""
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def raise_abort(*args, **kwargs):
        raise typer.Abort()

    monkeypatch.setattr("typer.prompt", raise_abort)
    entries = [_make_entry()]
    with patch("sparkcli.ui.validation.render_table"):
        with pytest.raises(typer.Exit) as exc_info:
            prompt_validation(entries)
    assert exc_info.value.exit_code == 3


# ---- render_table tests -------------------------------------------------


def _capture_table(entries: list[ValidationEntry]) -> str:
    """Render entries using a recording Rich Console and return exported text."""
    from rich.console import Console
    from sparkcli.ui import validation as v

    console = Console(record=True, width=200)
    original = v.Console

    def mock_console_factory(**kwargs):
        # Return our recording console
        return console

    with patch.object(v, "Console", mock_console_factory):
        render_table(entries)

    return console.export_text()


def test_render_table_includes_utf8_company():
    """Company name with UTF-8 accents must appear in the rendered output."""
    entry = _make_entry(company_normalized="Société Générale")
    text = _capture_table([entry])
    assert "Société Générale" in text


def test_render_table_warning_marker_low_confidence():
    """Low confidence (< 0.7) must trigger the [~] warning marker."""
    entry = _make_entry(
        confidence=0.3,
        date_ambiguous=False,
        used_fallback_date=False,
    )
    text = _capture_table([entry])
    assert "[~]" in text


def test_render_table_warning_marker_date_ambiguous():
    """date_ambiguous=True must trigger [~] warning (independent of confidence and fallback)."""
    entry = _make_entry(
        date_ambiguous=True,
        confidence=0.95,
        used_fallback_date=False,
    )
    text = _capture_table([entry])
    assert "[~]" in text


def test_render_table_warning_marker_fallback_date():
    """used_fallback_date=True must trigger [~] warning (independent of other flags)."""
    entry = ValidationEntry(
        envelope=_make_envelope(),
        metadata=_make_meta(
            date_ambiguous=False,
            confidence=0.95,
        ),
        pdf_path=Path("/tmp/invoice.pdf"),
        dest_path=Path("/tmp/dest/file.pdf"),
        used_fallback_date=True,
    )
    text = _capture_table([entry])
    assert "[~]" in text


def test_render_table_fallback_date_shows_email_date():
    """When invoice_date is None, date column shows '(email: YYYY-MM-DD)' format."""
    entry = ValidationEntry(
        envelope=_make_envelope(
            received_at=datetime(2026, 3, 15, 10, 0, 0, tzinfo=timezone.utc)
        ),
        metadata=_make_meta(invoice_date=None),
        pdf_path=Path("/tmp/invoice.pdf"),
        dest_path=None,
    )
    text = _capture_table([entry])
    assert "(email: 2026-03-15)" in text


def test_render_table_empty_entries():
    """Empty entries list must produce 'No invoices detected' placeholder."""
    text = _capture_table([])
    assert "No invoices detected" in text

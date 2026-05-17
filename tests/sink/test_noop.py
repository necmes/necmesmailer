"""Tests for necmesmailer.sink.noop — NoopSinkAdapter (D-11)."""

from __future__ import annotations

from pathlib import Path

from necmesmailer.sink.adapter import InvoiceSinkAdapter
from necmesmailer.sink.noop import NoopSinkAdapter
from necmesmailer.sink.types import SinkPushResult


def test_noop_push_returns_not_configured(tmp_path: Path) -> None:
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.4\nstub\n%%EOF\n")
    r = NoopSinkAdapter().push(pdf, message_id="msg-1")
    assert isinstance(r, SinkPushResult)
    assert r.ok is False
    assert r.error is not None
    assert "non configuré" in r.error


def test_noop_health_check_returns_none() -> None:
    assert NoopSinkAdapter().health_check() is None


def test_noop_is_invoice_sink_adapter() -> None:
    assert isinstance(NoopSinkAdapter(), InvoiceSinkAdapter)


def test_noop_repr_is_safe() -> None:
    # No token to leak — repr must be the bare class name (T-05-01-01 by construction).
    assert repr(NoopSinkAdapter()) == "NoopSinkAdapter()"

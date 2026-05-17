"""Tests for necmesmailer.sink.adapter — InvoiceSinkAdapter ABC + error hierarchy.

Covers (SINK-01, SINK-04, SINK-07):
- ABC enforcement: InvoiceSinkAdapter() raises TypeError.
- The two abstractmethods are exactly {push, health_check}.
- Six error subclasses all derive from InvoiceSinkError (which derives from Exception).
- Error constructor stashes status, body_snippet (truncated to 500), pennylane_error_code.
- SinkPushResult model_config has extra='forbid'.
- SinkPushResult default fields (attachment_id, invoice_id, error) are None.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from necmesmailer.sink.adapter import (
    InvoiceSinkAdapter,
    InvoiceSinkError,
    SinkAuthError,
    SinkConflictError,
    SinkPermissionError,
    SinkRateLimitError,
    SinkTransportError,
    SinkValidationError,
)
from necmesmailer.sink.types import SinkPushResult


def test_invoice_sink_adapter_cannot_be_instantiated_directly() -> None:
    with pytest.raises(TypeError):
        InvoiceSinkAdapter()  # type: ignore[abstract]


def test_invoice_sink_adapter_has_two_abstractmethods() -> None:
    assert InvoiceSinkAdapter.__abstractmethods__ == frozenset({"push", "health_check"})


def test_invoice_sink_error_hierarchy() -> None:
    assert issubclass(InvoiceSinkError, Exception)
    for sub in (
        SinkAuthError,
        SinkPermissionError,
        SinkValidationError,
        SinkRateLimitError,
        SinkTransportError,
        SinkConflictError,
    ):
        assert issubclass(sub, InvoiceSinkError)


def test_invoice_sink_error_carries_status_and_body_snippet() -> None:
    exc = SinkAuthError(
        "bad",
        status=401,
        body_snippet='{"error":"unauthorized"}',
        pennylane_error_code="invalid_token",
    )
    assert str(exc) == "bad"
    assert exc.status == 401
    assert exc.body_snippet == '{"error":"unauthorized"}'
    assert exc.pennylane_error_code == "invalid_token"


def test_invoice_sink_error_truncates_body_snippet_to_500_chars() -> None:
    long_body = "x" * 1000
    exc = SinkValidationError("422", body_snippet=long_body)
    assert exc.body_snippet is not None
    assert len(exc.body_snippet) == 500


def test_invoice_sink_error_body_snippet_none_when_omitted() -> None:
    exc = InvoiceSinkError("oops")
    assert exc.status is None
    assert exc.body_snippet is None
    assert exc.pennylane_error_code is None


def test_sink_push_result_extra_forbid() -> None:
    with pytest.raises(ValidationError):
        SinkPushResult(ok=True, weird_field="x")  # type: ignore[call-arg]


def test_sink_push_result_defaults() -> None:
    r = SinkPushResult(ok=False)
    assert r.ok is False
    assert r.attachment_id is None
    assert r.invoice_id is None
    assert r.error is None


def test_sink_push_result_accepts_all_fields() -> None:
    r = SinkPushResult(
        ok=True, attachment_id="44499550208", invoice_id="123", error=None
    )
    assert r.ok is True
    assert r.attachment_id == "44499550208"
    assert r.invoice_id == "123"

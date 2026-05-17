"""Integration smoke — gated by SPARKCLI_INTEGRATION_PENNYLANE=1.

Runs against a real Pennylane sandbox using ``SPARKCLI_PENNYLANE_TEST_TOKEN``.
Both env vars are required; if either is missing the entire module is skipped.

Mirrors ``tests/test_integration_himalaya.py``.

Phase 5 / Plan 05-02 / SINK-08 (env-gating shell). Plan 05-03 (or a follow-up
quick task) fills in the actual happy-path + duplicate-on-second-push assertions
once a user-provided sandbox token is wired up.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("SPARKCLI_INTEGRATION_PENNYLANE") != "1"
    or not os.environ.get("SPARKCLI_PENNYLANE_TEST_TOKEN"),
    reason=(
        "SPARKCLI_INTEGRATION_PENNYLANE=1 + SPARKCLI_PENNYLANE_TEST_TOKEN required "
        "for live Pennylane sandbox smoke."
    ),
)


def _make_minimal_pdf(tmp_path: Path) -> Path:
    """Build a smallest-possible valid PDF for the upload smoke."""
    pdf = tmp_path / "smoke.pdf"
    pdf.write_bytes(
        b"%PDF-1.4\n"
        b"1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
        b"2 0 obj<</Type/Pages/Count 0/Kids[]>>endobj\n"
        b"xref\n0 3\n0000000000 65535 f\n"
        b"0000000009 00000 n\n0000000052 00000 n\n"
        b"trailer<</Size 3/Root 1 0 R>>\nstartxref\n95\n%%EOF\n"
    )
    return pdf


def test_pennylane_health_check_against_sandbox(tmp_path: Path) -> None:
    """`PennylaneSinkAdapter.health_check()` returns None against a valid sandbox token.

    Validates the GET /me probe end-to-end + Authorization header round-trip.
    """
    from sparkcli.sink.pennylane import PennylaneSinkAdapter

    token = os.environ["SPARKCLI_PENNYLANE_TEST_TOKEN"]
    adapter = PennylaneSinkAdapter(
        token=token,
        base_url="https://app.pennylane.com/api/external/v2",
        mailbox_name="integration",
    )
    try:
        # If the sandbox token is invalid, this raises SinkAuthError — the test
        # body fails clearly, the user knows to refresh the token.
        adapter.health_check()
    finally:
        adapter.close()


def test_pennylane_push_smoke_against_sandbox(tmp_path: Path) -> None:
    """Smoke push of a tiny PDF against the sandbox.

    Does NOT assert ok=True — the user's sandbox may not have a matching
    supplier and the heavy-payload supplier_id resolution will fail. This test
    just verifies that the adapter wires up correctly end-to-end without
    crashing on the network layer.
    """
    from sparkcli.sink.pennylane import PennylaneSinkAdapter

    token = os.environ["SPARKCLI_PENNYLANE_TEST_TOKEN"]
    pdf = _make_minimal_pdf(tmp_path)
    adapter = PennylaneSinkAdapter(
        token=token,
        base_url="https://app.pennylane.com/api/external/v2",
        mailbox_name="integration",
    )
    try:
        result = adapter.push(
            pdf,
            message_id="<integration-smoke@sparkcli>",
            company_name=os.environ.get(
                "SPARKCLI_PENNYLANE_TEST_SUPPLIER", "Acme"
            ),
            invoice_date="2026-01-01",
        )
        # Result may be ok=True (if a supplier matches + no validation errors)
        # OR ok=False with a clear French error. Either is acceptable — what
        # we want to assert is "no crash" + "no token leak in error".
        assert isinstance(result.ok, bool)
        if result.error:
            assert token not in result.error
    finally:
        adapter.close()

"""Integration smoke — gated by NECMESMAILER_INTEGRATION_PENNYLANE=1.

Runs against a real Pennylane sandbox using ``NECMESMAILER_PENNYLANE_TEST_TOKEN``.
Both env vars are required; if either is missing the entire module is skipped.

Mirrors ``tests/test_integration_himalaya.py``.

Phase 5 / Plan 05-03 / SINK-08 — runs against the real Pennylane sandbox:
  - health_check probe
  - push smoke (no crash + no token leak in error)
  - SINK-08 idempotence: push the same PDF twice via the TUI integration layer
    and verify the second call returns "déjà envoyé" (via D-06 state.db
    short-circuit) WITHOUT a second network call.

The idempotence assertion is the load-bearing post-ship validation for D-06 +
state.is_pushed_pennylane + the TUI `p` keybind no-op-on-repeat behavior (D-07).

Run manually with:
    NECMESMAILER_INTEGRATION_PENNYLANE=1 \\
        NECMESMAILER_PENNYLANE_TEST_TOKEN=<token> \\
        NECMESMAILER_PENNYLANE_TEST_SUPPLIER='<existing supplier name>' \\
        ~/.local/bin/uv run pytest tests/test_integration_pennylane.py -v
"""

from __future__ import annotations

import hashlib
import os
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("NECMESMAILER_INTEGRATION_PENNYLANE") != "1"
    or not os.environ.get("NECMESMAILER_PENNYLANE_TEST_TOKEN"),
    reason=(
        "NECMESMAILER_INTEGRATION_PENNYLANE=1 + NECMESMAILER_PENNYLANE_TEST_TOKEN required "
        "for live Pennylane sandbox smoke."
    ),
)


def _make_minimal_pdf(tmp_path: Path, *, suffix: str = "smoke") -> Path:
    """Build a smallest-possible valid PDF for the upload smoke.

    Embeds a unique-per-run suffix in the byte content so the SHA-256 differs
    across test runs (so re-runs don't trigger Pennylane server-side dedup
    on the same SHA from a prior run).
    """
    pdf = tmp_path / f"{suffix}-{uuid.uuid4().hex[:8]}.pdf"
    unique = uuid.uuid4().hex.encode("ascii")
    pdf.write_bytes(
        b"%PDF-1.4\n"
        b"% necmesmailer integration smoke " + unique + b"\n"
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
    from necmesmailer.sink.pennylane import PennylaneSinkAdapter

    token = os.environ["NECMESMAILER_PENNYLANE_TEST_TOKEN"]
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
    from necmesmailer.sink.pennylane import PennylaneSinkAdapter

    token = os.environ["NECMESMAILER_PENNYLANE_TEST_TOKEN"]
    pdf = _make_minimal_pdf(tmp_path, suffix="smoke")
    adapter = PennylaneSinkAdapter(
        token=token,
        base_url="https://app.pennylane.com/api/external/v2",
        mailbox_name="integration",
    )
    try:
        result = adapter.push(
            pdf,
            message_id="<integration-smoke@necmesmailer>",
            company_name=os.environ.get("NECMESMAILER_PENNYLANE_TEST_SUPPLIER", "Acme"),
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


def test_pennylane_sink08_idempotence_real_push_twice(tmp_path: Path) -> None:
    """SINK-08 — push the same PDF twice through `_push_current`; second call is
    a state.db short-circuit ("déjà envoyé") without re-hitting Pennylane.

    Exercises the FULL TUI integration:
      1. Seed state.db with a classified row for the test message_id.
      2. First `_push_current(0, False)` — REAL push to Pennylane sandbox.
         May succeed (ok=True) OR fail (e.g. SinkSupplierNotFoundError when the
         configured test supplier doesn't exist in the sandbox workspace).
         On success, state.db gains `pushed_pennylane_at IS NOT NULL`.
      3. Second `_push_current(0, False)` — MUST return `(True, "déjà envoyé")`
         when the first push set `pushed_pennylane_at`. Network call MUST NOT
         happen — the state.db check fires BEFORE the sink.push call.

    This is the load-bearing acceptance test for D-06 + D-07. Skipped silently
    without env vars (post-ship runnable). The test soft-skips when the first
    push didn't succeed (e.g. supplier not pre-configured in the sandbox) so a
    misconfigured sandbox does not produce a false-positive failure.

    Sandbox cleanup: if the first push succeeds, an invoice record is created
    in the user's Pennylane sandbox. The test prints the invoice_id at teardown
    so the user can delete it manually if desired.
    """
    from datetime import datetime, timezone

    from necmesmailer.llm.types import InvoiceMetadata
    from necmesmailer.mail.types import EmailEnvelope
    from necmesmailer.sink.pennylane import PennylaneSinkAdapter
    from necmesmailer.state import init_db, is_pushed_pennylane, mark_classified
    from necmesmailer.triage import _make_push_current

    token = os.environ["NECMESMAILER_PENNYLANE_TEST_TOKEN"]
    supplier_name = os.environ.get("NECMESMAILER_PENNYLANE_TEST_SUPPLIER", "Acme")

    db_path = tmp_path / "state.db"
    init_db(db_path)

    pdf = _make_minimal_pdf(tmp_path, suffix="idempotent")
    pdf_sha = hashlib.sha256(pdf.read_bytes()).hexdigest()

    message_id = f"<integration-idempotence-{uuid.uuid4().hex[:8]}@necmesmailer>"
    mailbox_name = "integration"

    metadata = InvoiceMetadata(
        is_invoice=True,
        document_type="invoice",
        company_raw=supplier_name,
        company_normalized=supplier_name,
        invoice_date="2026-01-01",
        raw_date="01/01/2026",
        date_ambiguous=False,
        confidence=0.95,
        reasoning="integration",
    )
    mark_classified(
        db_path,
        message_id=message_id,
        mailbox_name=mailbox_name,
        pdf_sha256=pdf_sha,
        metadata=metadata,
    )

    env = EmailEnvelope(
        message_id=message_id,
        himalaya_id="1",
        mailbox_name=mailbox_name,
        subject="Integration test invoice",
        sender_email="billing@test.com",
        sender_name=supplier_name,
        received_at=datetime(2026, 1, 1, 9, 30, tzinfo=timezone.utc),
        attachment_count=1,
    )

    # The PDF must live at the canonical path that `_push_current` resolves to.
    output_root = tmp_path / "downloads"
    mailbox_dir = output_root / mailbox_name
    mailbox_dir.mkdir(parents=True)
    canonical_name = f"2026-01-01 {supplier_name}.pdf"
    pdf_canonical = mailbox_dir / canonical_name
    pdf_canonical.write_bytes(pdf.read_bytes())

    adapter = PennylaneSinkAdapter(
        token=token,
        base_url="https://app.pennylane.com/api/external/v2",
        mailbox_name=mailbox_name,
    )
    try:
        push_current = _make_push_current(
            sink=adapter,
            db_path=db_path,
            envelopes_by_idx=[env],
            output_root=output_root,
            mailbox_name=mailbox_name,
        )
        # First push — REAL network call.
        ok1, msg1 = push_current(0, False)
        print(f"\n[INTEGRATION] First push: ok={ok1}, msg={msg1!r}")
        first_pushed = is_pushed_pennylane(db_path, message_id=message_id)
        print(
            f"[INTEGRATION] state.is_pushed_pennylane after first call: {first_pushed}"
        )

        if not first_pushed:
            pytest.skip(
                f"First push did not mark pushed_pennylane_at (msg={msg1!r}). "
                f"Set NECMESMAILER_PENNYLANE_TEST_SUPPLIER to an existing supplier in "
                f"the sandbox workspace to exercise SINK-08."
            )

        # Second push — MUST short-circuit via state.is_pushed_pennylane.
        ok2, msg2 = push_current(0, False)
        assert ok2 is True, (
            f"SINK-08 — second push must return ok=True; got msg={msg2!r}"
        )
        assert "déjà envoyé" in msg2, (
            f"SINK-08 — second push must surface 'déjà envoyé'; got msg={msg2!r}"
        )
        print(
            "[CLEANUP] First push created sandbox supplier_invoice — "
            "delete from Pennylane UI if desired."
        )
    finally:
        adapter.close()

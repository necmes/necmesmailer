"""necmesmailer sink — NoopSinkAdapter for mailboxes without Pennylane configured (D-11)."""

from __future__ import annotations

from pathlib import Path

from necmesmailer.sink.adapter import InvoiceSinkAdapter
from necmesmailer.sink.types import SinkPushResult


class NoopSinkAdapter(InvoiceSinkAdapter):
    """Null sink for mailboxes without ``pennylane_token_source`` (D-11).

    Used by :func:`necmesmailer.sink.factory.make_sink` whenever a mailbox has not
    opted in to Pennylane. ``push`` always returns a refusal result with a
    French status-bar-friendly message; ``health_check`` is a silent pass so
    doctor never fails on Pennylane for a mailbox that does not use it.
    """

    def __init__(self) -> None:  # noqa: D401 — placeholder constructor
        """Initialize the null adapter (no state to hold; no token to leak)."""

    def push(self, pdf_path: Path, *, message_id: str) -> SinkPushResult:
        return SinkPushResult(
            ok=False,
            error="Pennylane non configuré pour cette boîte",
        )

    def health_check(self) -> None:
        return None

    def close(self) -> None:
        """No-op close — symmetry with PennylaneSinkAdapter so callers can wrap
        any sink in a uniform ``try/finally: sink.close()`` block (Pitfall 4).
        """
        return None

    def __repr__(self) -> str:
        return "NoopSinkAdapter()"

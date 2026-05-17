"""necmesmailer sink — domain types (SinkPushResult)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class SinkPushResult(BaseModel):
    """Result of a single :meth:`InvoiceSinkAdapter.push` call.

    Mirrors the LLM-types convention (``extra='forbid'`` + per-field docstrings).
    Adapters never raise for normal failures — they wrap all transport / 4xx / 5xx
    outcomes into ``SinkPushResult(ok=False, error=...)`` so the TUI can render a
    terse status without try/except scaffolding.
    """

    model_config = ConfigDict(extra="forbid")

    ok: bool
    """True iff the PDF is now registered in the sink workspace.

    False covers both real failures and pre-flight refusals (NoopSinkAdapter,
    duplicate detection — Pitfall 2 treats SinkConflictError as ok=True visually
    but ok=False here so the TUI can distinguish 'already there' from 'just pushed').
    """

    attachment_id: str | None = None
    """Pennylane file_attachment id from POST /file_attachments (D-15 step 1).

    Stringified for state.db round-trip safety. Sandbox spike confirms the API
    returns numeric ids (e.g. 44499550208) but the column is TEXT.
    """

    invoice_id: str | None = None
    """Pennylane supplier_invoice id from POST /supplier_invoices/import (D-15 step 2)."""

    error: str | None = None
    """Truncated error message for the TUI status bar (≤500 chars; caller responsibility)."""

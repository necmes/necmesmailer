"""InvoiceMetadata Pydantic v2 model — the single output schema for all LLM backends.

Requirements satisfied:
- LLM-02: structured output with all required fields
- LLM-03: company_normalized field for legal-suffix stripping (prompt-driven)
- LLM-04: date_ambiguity surfaced via date_ambiguous flag

Design decisions (locked by planning_context):
- invoice_date: str | None — NOT date | None. Pydantic v2 date coercion rejects
  non-ISO LLM output such as "05/06/2026" or "5 juin 2026". Runner normalizes
  downstream. DB column stays TEXT.
- extra="forbid" ensures unknown LLM-emitted fields fail loudly so schema drift
  is caught early rather than silently ignored.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict


class InvoiceMetadata(BaseModel):
    """Structured invoice classification output from any LLMBackend.

    Fields are populated by the LLM from either structured-output (Claude) or
    model_validate_json (Ollama). The runner treats this as the authoritative
    source of truth for Phase 4 filename construction and validation UI.
    """

    model_config = ConfigDict(extra="forbid")

    is_invoice: bool
    """True only for actual invoices (facture). Quotes, receipts, reminders are False."""

    document_type: Literal["invoice", "quote", "receipt", "reminder", "other", "not_a_document"]
    """Finer classification — prevents is_invoice=True on quotes/devis (LLM-04)."""

    company_raw: str
    """Company name exactly as it appears on the document."""

    company_normalized: str
    """company_raw with legal suffixes stripped by the LLM (SAS, SARL, Inc, GmbH, etc.)."""

    invoice_date: str | None
    """Date in any string format the LLM produced, or None if undetectable.

    MUST remain str — not date — to accept non-ISO LLM output such as
    "05/06/2026" or "5 juin 2026" without Pydantic rejecting the response.
    The runner normalises to a date object for filename construction.
    """

    raw_date: str
    """Date string exactly as written in the document (audit + ambiguity signal)."""

    date_ambiguous: bool
    """True when DD/MM and MM/DD are both valid calendar dates for raw_date.

    Set by the LLM based on document language and currency heuristics (LLM-04).
    Phase 4 surfaces this flag to the user in the validation UI.
    """

    confidence: float
    """LLM self-reported confidence (0.0–1.0) in the extraction."""

    reasoning: str
    """One-line LLM explanation of the classification decision (debug/audit)."""

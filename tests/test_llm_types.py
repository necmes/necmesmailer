"""Unit tests for sparkcli.llm.types — InvoiceMetadata schema (LLM-02, LLM-03, LLM-04).

Validates:
- All 9 required fields accepted
- Extra fields rejected (extra="forbid")
- invoice_date accepts str or None (NOT date — planning_context locked decision)
- document_type Literal enforcement
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from sparkcli.llm.types import InvoiceMetadata


VALID_PAYLOAD: dict = {
    "is_invoice": True,
    "document_type": "invoice",
    "company_raw": "Acme SAS",
    "company_normalized": "Acme",
    "invoice_date": "2026-05-12",
    "raw_date": "12/05/2026",
    "date_ambiguous": False,
    "confidence": 0.95,
    "reasoning": "Document contains invoice number, VAT, and total amount.",
}


class TestInvoiceMetadataValidation:
    def test_invoice_metadata_validates_full_payload(self) -> None:
        """Constructing InvoiceMetadata with all valid fields must not raise."""
        meta = InvoiceMetadata(**VALID_PAYLOAD)
        assert meta.is_invoice is True
        assert meta.company_normalized == "Acme"
        assert meta.confidence == 0.95

    def test_invoice_metadata_rejects_extra_field(self) -> None:
        """extra="forbid" must cause ValidationError when unknown field supplied."""
        with pytest.raises(ValidationError):
            InvoiceMetadata(**VALID_PAYLOAD, unknown_field="oops")

    def test_invoice_metadata_invoice_date_can_be_str_or_none(self) -> None:
        """invoice_date must accept both a string value and None.

        This is the locked planning_context decision: str | None, NOT date | None.
        Pydantic date coercion would reject non-ISO LLM output like "05/06/2026".
        """
        # String value
        meta_str = InvoiceMetadata(**{**VALID_PAYLOAD, "invoice_date": "2026-05-12"})
        assert meta_str.invoice_date == "2026-05-12"

        # None value
        meta_none = InvoiceMetadata(**{**VALID_PAYLOAD, "invoice_date": None})
        assert meta_none.invoice_date is None

    def test_invoice_metadata_document_type_literal_enforced(self) -> None:
        """document_type must reject values outside the defined Literal."""
        with pytest.raises(ValidationError):
            InvoiceMetadata(**{**VALID_PAYLOAD, "document_type": "random"})

"""LLM prompt constants for invoice analysis.

Requirements: LLM-02 (structured output), LLM-03 (company normalization),
LLM-04 (date ambiguity flagging, false-positive prevention).

Prompts are tuned empirically — version controlled here so changes are reviewable.
Do not inline the JSON schema here; the LLM backends pass it separately via
format= (Ollama) or output_format= (Claude) so it stays in sync with the model.
"""

from __future__ import annotations

SYSTEM_PROMPT = """\
You are an invoice analysis assistant. Your task is to analyze business documents \
and extract structured invoice metadata in the exact JSON schema provided.

## Document Classification Rules (LLM-04 false-positive prevention)

Classify document_type accurately using these rules:
- "invoice": An actual invoice / facture requesting payment. Must have an invoice \
number, total amount, and payment request.
- "quote": A price estimate / devis / offre de prix — NOT an invoice. No payment \
has been requested.
- "receipt": A payment confirmation / reçu / ticket de caisse — payment already made.
- "reminder": A payment reminder / relance / avis d'échéance — a follow-up for an \
unpaid invoice.
- "other": Business document that does not fit the above categories.
- "not_a_document": Not a recognizable business document (image, blank page, etc.).

IMPORTANT: Set is_invoice=true ONLY for actual invoices (document_type="invoice"). \
All other document types MUST have is_invoice=false.

## Company Name Normalization Rules (LLM-03)

- company_raw: Copy the company name exactly as it appears on the document.
- company_normalized: Remove legal entity suffixes from company_raw. Do not include \
the suffix in either field. Examples of suffixes to remove:
  SAS, SARL, SA, SNC, EURL, S.A.S., S.A.R.L., Inc., LLC, Ltd., GmbH, AG, KG, \
  S.r.l., S.p.A., S.L., Corp., Co., N.V., B.V., PLC, and regional equivalents.
  Example: "Acme SAS" → company_raw="Acme SAS", company_normalized="Acme"
  Example: "Acme SAS au capital de €10,000" → company_normalized="Acme"

## Date Format Heuristics (LLM-04)

- invoice_date: Output the date in any format you detect; the runner normalizes it.
- raw_date: Copy the date string exactly as written in the document.
- date_ambiguous: Set to true when BOTH of these are true:
    1. The date format is ambiguous (e.g., "05/06/2026" — could be May 6 or June 5)
    2. Both DD/MM and MM/DD produce valid calendar dates

  Context heuristics for disambiguation:
  - French document or € currency → prefer DD/MM/YYYY interpretation
  - English document or $ currency → prefer MM/DD/YYYY interpretation
  - YYYY-MM-DD (ISO 8601) is always unambiguous

  When date_ambiguous=true, set invoice_date to your best-effort interpretation \
based on the above heuristics. Never silently choose without flagging ambiguity.

## Output Guidelines

- confidence: Your certainty score from 0.0 to 1.0 for the overall extraction.
- reasoning: One concise sentence explaining your classification decision.
- If a field value cannot be determined from the document, use null for nullable \
fields or an empty string for required string fields.
"""

USER_PROMPT_TEMPLATE = """\
Analyze this document and return InvoiceMetadata.

Document text:
{text}

Analyze this document and return InvoiceMetadata.
"""

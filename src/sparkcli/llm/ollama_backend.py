"""Ollama backend for sparkcli.llm — local vision-model invoice classification.

Uses the ollama Python SDK exclusively (SDK-only, no subprocess).
Implements the LLMBackend Protocol.

Security: All LLM interaction goes through ollama.Client SDK methods.
Quality gates: try/except around model_validate_json (T-03-01-01, ~6% failure).
Performance: keep_alive="10m" prevents cold-start model reloads mid-batch.
"""

from __future__ import annotations

import logging
from pathlib import Path

import ollama
from pydantic import ValidationError

from sparkcli.llm.backend import OllamaModelMissingError, OllamaUnavailableError
from sparkcli.llm.prompts import SYSTEM_PROMPT, USER_PROMPT_TEMPLATE
from sparkcli.llm.types import InvoiceMetadata
from sparkcli.pdf.processor import extract_text, is_image_only, render_page_png

logger = logging.getLogger(__name__)

# Maximum characters of PDF text passed to the LLM per call.
# Truncation is logged so long invoices can be debugged.
_TEXT_TRUNCATION_LIMIT = 8000


class OllamaBackend:
    """LLM backend that uses a local Ollama vision model for invoice classification.

    Satisfies the LLMBackend Protocol. Intended to be created via make_llm_backend().
    """

    def __init__(self, host: str, model: str) -> None:
        """Initialize OllamaBackend.

        Args:
            host: Ollama daemon base URL, e.g. "http://localhost:11434".
            model: Model tag to use, e.g. "qwen2.5vl:7b".
        """
        self._host = host
        self._model = model
        self._client = ollama.Client(host=host)

    def health_check(self) -> None:
        """Verify Ollama is running and the configured model is available.

        Raises:
            OllamaUnavailableError: if the Ollama daemon is unreachable.
            OllamaModelMissingError: if the configured model has not been pulled.
        """
        try:
            models = self._client.list()
        except Exception as exc:
            raise OllamaUnavailableError(
                f"Ollama not running at {self._host}: {exc}"
            ) from exc

        available = [m.model for m in models.models]
        if self._model not in available:
            raise OllamaModelMissingError(
                f"Model '{self._model}' not found. Pull with: ollama pull {self._model}"
            )

    def analyze_invoice(self, pdf_path: Path) -> InvoiceMetadata | None:
        """Classify a PDF as invoice and extract metadata using Ollama vision.

        Pre-flight gate: returns None immediately for image-only PDFs (LLM-05,
        T-03-01-04) without making any LLM call.

        Args:
            pdf_path: Path to the PDF file to analyze.

        Returns:
            InvoiceMetadata if the LLM responded with valid structured output.
            None if the PDF is image-only, the LLM response is invalid JSON, or
            a transport error occurs.
        """
        # --- Gate: image-only check (must happen BEFORE LLM call) ---
        if is_image_only(pdf_path):
            logger.info("image-only PDF skipped: %s", pdf_path)
            return None

        # --- Extract text (all pages) ---
        text = extract_text(pdf_path)
        if len(text) > _TEXT_TRUNCATION_LIMIT:
            logger.info(
                "PDF text truncated from %d to %d chars: %s",
                len(text),
                _TEXT_TRUNCATION_LIMIT,
                pdf_path,
            )
            text = text[:_TEXT_TRUNCATION_LIMIT]

        # --- Render page 0 as PNG for vision input ---
        png_bytes = render_page_png(pdf_path, page_num=0, dpi=144)

        # --- Build prompt ---
        prompt = USER_PROMPT_TEMPLATE.format(text=text)

        # --- Call Ollama (with transport error protection) ---
        try:
            response = self._client.chat(
                model=self._model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": prompt, "images": [png_bytes]},
                ],
                format=InvoiceMetadata.model_json_schema(),
                options={"temperature": 0.0, "keep_alive": "10m"},
            )
        except Exception as exc:
            logger.warning(
                "Ollama transport error for %s: %s — skipping", pdf_path, exc
            )
            return None

        # --- Parse structured output (T-03-01-01: ~6% validation failure rate) ---
        raw_content = response.message.content
        try:
            return InvoiceMetadata.model_validate_json(raw_content)
        except ValidationError as exc:
            # Log raw content truncated to 500 chars (T-03-01-09: avoid log-flood)
            logger.warning(
                "Ollama structured output validation failed for %s: %s "
                "— raw content (truncated): %s",
                pdf_path,
                exc,
                raw_content[:500],
            )
            return None

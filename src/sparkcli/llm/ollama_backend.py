"""Ollama backend for sparkcli.llm — local model invoice classification.

Routing strategy:
- PDF with text layer (most invoices) → text model (qwen2.5:7b) — fast path, no image render
- PDF without text layer (scanned/image-only) → vision model (qwen2.5vl:7b) — slow path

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

_TEXT_TRUNCATION_LIMIT = 8000


class OllamaBackend:
    """LLM backend that uses local Ollama models for invoice classification.

    Routes to text or vision model based on PDF content (see module docstring).
    Satisfies the LLMBackend Protocol. Created via make_llm_backend().
    """

    def __init__(self, host: str, text_model: str, vision_model: str) -> None:
        """Initialize OllamaBackend.

        Args:
            host: Ollama daemon base URL, e.g. "http://localhost:11434".
            text_model: Tag for text-only model, e.g. "qwen2.5:7b" (PDFs with text layer).
            vision_model: Tag for vision model, e.g. "qwen2.5vl:7b" (image-only PDFs).
        """
        self._host = host
        self._text_model = text_model
        self._vision_model = vision_model
        self._client = ollama.Client(host=host)

    def health_check(self) -> None:
        """Verify Ollama is running and both configured models are available.

        Raises:
            OllamaUnavailableError: if the Ollama daemon is unreachable.
            OllamaModelMissingError: if either model has not been pulled.
        """
        try:
            models = self._client.list()
        except Exception as exc:
            raise OllamaUnavailableError(
                f"Ollama not running at {self._host}: {exc}"
            ) from exc

        available = [m.model for m in models.models]
        missing = [
            m for m in (self._text_model, self._vision_model) if m not in available
        ]
        if missing:
            raise OllamaModelMissingError(
                f"Model(s) not found: {missing}. "
                f"Pull with: {' && '.join(f'ollama pull {m}' for m in missing)}"
            )

    def analyze_invoice(self, pdf_path: Path) -> InvoiceMetadata | None:
        """Classify a PDF as invoice and extract metadata using Ollama.

        Routes to text or vision model based on whether the PDF has a text layer.

        Args:
            pdf_path: Path to the PDF file to analyze.

        Returns:
            InvoiceMetadata if the LLM responded with valid structured output.
            None on LLM transport error or invalid structured output.
        """
        # If user configured both models to the same vision model, force vision path always
        # (best quality — model gets text layout context from the rendered image).
        force_vision = self._text_model == self._vision_model

        if force_vision or is_image_only(pdf_path):
            logger.info(
                "vision path — model %s: %s",
                self._vision_model,
                pdf_path,
            )
            text = "" if is_image_only(pdf_path) else extract_text(pdf_path)
            if len(text) > _TEXT_TRUNCATION_LIMIT:
                text = text[:_TEXT_TRUNCATION_LIMIT]
            png_bytes = render_page_png(pdf_path, page_num=0, dpi=144)
            return self._call_ollama(
                model=self._vision_model,
                text=text,
                images=[png_bytes],
                pdf_path=pdf_path,
            )

        # Text-only fast path — used when text_model != vision_model
        text = extract_text(pdf_path)
        if len(text) > _TEXT_TRUNCATION_LIMIT:
            logger.info(
                "PDF text truncated from %d to %d chars: %s",
                len(text),
                _TEXT_TRUNCATION_LIMIT,
                pdf_path,
            )
            text = text[:_TEXT_TRUNCATION_LIMIT]
        return self._call_ollama(
            model=self._text_model,
            text=text,
            images=None,
            pdf_path=pdf_path,
        )

    def _call_ollama(
        self,
        model: str,
        text: str,
        images: list[bytes] | None,
        pdf_path: Path,
    ) -> InvoiceMetadata | None:
        """Invoke Ollama chat with structured output. Returns None on error."""
        prompt = USER_PROMPT_TEMPLATE.format(text=text)
        user_msg: dict = {"role": "user", "content": prompt}
        if images:
            user_msg["images"] = images

        try:
            response = self._client.chat(
                model=model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    user_msg,
                ],
                format=InvoiceMetadata.model_json_schema(),
                options={"temperature": 0.0, "keep_alive": "10m"},
            )
        except Exception as exc:
            logger.warning(
                "Ollama transport error for %s (model=%s): %s — skipping",
                pdf_path,
                model,
                exc,
            )
            return None

        raw_content = response.message.content
        try:
            return InvoiceMetadata.model_validate_json(raw_content)
        except ValidationError as exc:
            logger.warning(
                "Ollama structured output validation failed for %s (model=%s): %s "
                "— raw content (truncated): %s",
                pdf_path,
                model,
                exc,
                raw_content[:500],
            )
            return None

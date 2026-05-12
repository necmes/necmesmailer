"""Claude backend for sparkcli.llm — cloud PDF classification via Anthropic API.

Uses the anthropic Python SDK with messages.parse() GA API (no beta header needed
as of 2026). PDF is sent as a native document block — Claude handles image-only
PDFs natively by converting each page to an image internally.

Security:
- SDK-only: all API calls go through anthropic.Anthropic client methods.
- API key never logged (T-03-01-03).
- PDF size gate at 20 MB before base64 encoding (T-03-01-05).
"""

from __future__ import annotations

import base64
import logging
from pathlib import Path

import anthropic
from pydantic import ValidationError

from sparkcli.llm.backend import ClaudeAuthError, LLMBackendError
from sparkcli.llm.prompts import SYSTEM_PROMPT, USER_PROMPT_TEMPLATE
from sparkcli.llm.types import InvoiceMetadata
from sparkcli.pdf.processor import read_bytes

logger = logging.getLogger(__name__)

# T-03-01-05: PDFs larger than this threshold are skipped to avoid exceeding
# the Anthropic API's 32 MB request limit (base64 adds ~33% overhead).
_PDF_SIZE_LIMIT_BYTES = 20 * 1024 * 1024  # 20 MB


class ClaudeBackend:
    """LLM backend that uses Anthropic Claude for native PDF invoice classification.

    Satisfies the LLMBackend Protocol. Intended to be created via make_llm_backend().
    """

    def __init__(self, api_key: str, model: str) -> None:
        """Initialize ClaudeBackend.

        Args:
            api_key: Anthropic API key (get_secret_value() of SecretStr).
                     Never logged or included in error messages.
            model: Claude model ID, e.g. "claude-haiku-4-5".
        """
        self._client = anthropic.Anthropic(api_key=api_key)
        self._model = model

    def health_check(self) -> None:
        """Verify the Anthropic API key is valid via a minimal ping request.

        Raises:
            ClaudeAuthError: if the API key is invalid.
            LLMBackendError: for other API failures (network, rate limit, etc.).
        """
        try:
            self._client.messages.create(
                model=self._model,
                max_tokens=1,
                messages=[{"role": "user", "content": "ping"}],
            )
        except anthropic.AuthenticationError as exc:
            raise ClaudeAuthError("Invalid Anthropic API key") from exc
        except Exception as exc:
            raise LLMBackendError(f"Claude API health check failed: {exc}") from exc

    def analyze_invoice(self, pdf_path: Path) -> InvoiceMetadata | None:
        """Classify a PDF as invoice and extract metadata using Claude.

        Sends the PDF as a native document block (base64-encoded). Claude converts
        each page to an image internally — no is_image_only() gate needed.

        Args:
            pdf_path: Path to the PDF file to analyze.

        Returns:
            InvoiceMetadata if Claude responded with valid structured output.
            None if the PDF exceeds the size limit, or an API/validation error occurs.
        """
        # --- T-03-01-05: size gate (must check BEFORE read_bytes to avoid OOM) ---
        pdf_size = pdf_path.stat().st_size
        if pdf_size > _PDF_SIZE_LIMIT_BYTES:
            logger.warning(
                "PDF exceeds Claude 20 MB threshold — skipping to avoid "
                "32 MB request limit: %s (%d bytes)",
                pdf_path,
                pdf_size,
            )
            return None

        # --- Read and encode ---
        pdf_bytes = read_bytes(pdf_path)
        pdf_b64 = base64.standard_b64encode(pdf_bytes).decode("utf-8")

        # --- Build combined prompt (system instructions + user instruction) ---
        user_text = SYSTEM_PROMPT + "\n\n" + USER_PROMPT_TEMPLATE.format(
            text="(PDF content provided as document)"
        )

        # --- Call Claude via messages.parse() GA API (structured outputs, no beta header) ---
        try:
            response = self._client.messages.parse(
                model=self._model,
                max_tokens=512,
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "document",
                                "source": {
                                    "type": "base64",
                                    "media_type": "application/pdf",
                                    "data": pdf_b64,
                                },
                            },
                            {"type": "text", "text": user_text},
                        ],
                    }
                ],
                output_format=InvoiceMetadata,
            )
        except anthropic.APIError as exc:
            logger.warning(
                "Claude API error for %s: %s — skipping", pdf_path, exc
            )
            return None
        except Exception as exc:
            logger.warning(
                "Unexpected error calling Claude for %s: %s — skipping",
                pdf_path,
                exc,
            )
            return None

        # --- Return parsed output (already an InvoiceMetadata instance) ---
        try:
            return response.parsed_output
        except (ValidationError, AttributeError) as exc:
            logger.warning(
                "Claude parsed_output validation failed for %s: %s",
                pdf_path,
                exc,
            )
            return None

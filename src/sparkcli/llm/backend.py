"""LLMBackend Protocol and error hierarchy for sparkcli.llm.

Defines the structural contract that OllamaBackend and ClaudeBackend satisfy.
Using @runtime_checkable allows isinstance checks in tests and factory validation.

Error hierarchy (one subclass per backend failure mode — never expose raw
httpx/anthropic exceptions to callers):
- LLMBackendError  (base)
  - OllamaUnavailableError  (daemon not running / unreachable)
  - OllamaModelMissingError  (model not pulled)
  - ClaudeAuthError  (invalid or missing API key)
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable

from sparkcli.llm.types import InvoiceMetadata


class LLMBackendError(Exception):
    """Base error for all LLM backend failures.

    Callers should catch this class to handle any backend error uniformly,
    or catch specific subclasses for targeted handling.
    """


class OllamaUnavailableError(LLMBackendError):
    """Ollama daemon is not running or not reachable at the configured host."""


class OllamaModelMissingError(LLMBackendError):
    """The configured Ollama model has not been pulled to the local daemon."""


class ClaudeAuthError(LLMBackendError):
    """Anthropic API key is invalid or missing."""


@runtime_checkable
class LLMBackend(Protocol):
    """Structural protocol for LLM invoice classification backends.

    Both OllamaBackend and ClaudeBackend satisfy this protocol. The factory
    (make_llm_backend) returns an instance of one of these; callers only
    interact with this interface so switching backends requires no code changes.

    Contract notes:
    - analyze_invoice returns None when:
        (a) PDF is image-only — detected BEFORE the LLM call (Ollama path only;
            Claude handles image-only PDFs natively by converting pages to images)
        (b) LLM call fails irrecoverably (ValidationError on Ollama output, or
            transport failure handled internally)
      These are DISTINCT from is_invoice=False — which means the LLM analyzed
      the document but classified it as a non-invoice. Never conflate None
      (analysis skipped/failed) with is_invoice=False (analyzed, not an invoice).
    - health_check raises an LLMBackendError subclass on failure; never lets
      raw transport exceptions (httpx, anthropic.APIError) leak to callers.
    """

    def analyze_invoice(self, pdf_path: Path) -> InvoiceMetadata | None:
        """Classify the PDF and extract invoice metadata.

        Args:
            pdf_path: Path to the PDF file to analyze.

        Returns:
            InvoiceMetadata if the LLM successfully analyzed the document
            (is_invoice may be True or False depending on the document).
            None if the analysis was skipped (image-only) or failed.

        Raises:
            Nothing — transport and validation failures are handled internally
            and result in None. Only programming errors (e.g., file not found)
            propagate as standard OS exceptions.
        """
        ...

    def health_check(self) -> None:
        """Verify the backend is reachable and correctly configured.

        Should be called once before the pipeline loop, not per-PDF.

        Raises:
            OllamaUnavailableError: Ollama daemon is not running.
            OllamaModelMissingError: The configured model is not pulled.
            ClaudeAuthError: The Anthropic API key is invalid.
            LLMBackendError: Any other backend-specific failure.
        """
        ...

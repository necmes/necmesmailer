"""Unit tests for OllamaBackend — mocked ollama.Client.

Covers:
- Image-only PDF short-circuit (no LLM call made)
- Valid LLM response returns InvoiceMetadata
- ValidationError fallback returns None (Pitfall 2, ~6% safety net)
- keep_alive and temperature options are forwarded correctly
- format= schema matches InvoiceMetadata.model_json_schema()
- health_check error hierarchy
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from sparkcli.llm.backend import OllamaModelMissingError, OllamaUnavailableError
from sparkcli.llm.ollama_backend import OllamaBackend
from sparkcli.llm.types import InvoiceMetadata

# A valid InvoiceMetadata JSON payload for use in mocked responses
_VALID_JSON = json.dumps(
    {
        "is_invoice": True,
        "document_type": "invoice",
        "company_raw": "Acme SAS",
        "company_normalized": "Acme",
        "invoice_date": "2026-05-12",
        "raw_date": "12/05/2026",
        "date_ambiguous": False,
        "confidence": 0.95,
        "reasoning": "x",
    }
)


def _make_backend() -> tuple[OllamaBackend, MagicMock]:
    """Return (backend, mock_client) with ollama.Client patched."""
    with patch("sparkcli.llm.ollama_backend.ollama.Client") as mock_cls:
        mock_client = MagicMock()
        mock_cls.return_value = mock_client
        backend = OllamaBackend(
            host="http://localhost:11434",
            text_model="qwen2.5:7b",
            vision_model="qwen2.5vl:7b",
        )
    backend._client = mock_client
    return backend, mock_client


class TestAnalyzeInvoice:
    def test_analyze_invoice_routes_image_only_pdf_to_vision_model(
        self, image_only_pdf: Path
    ) -> None:
        """analyze_invoice must invoke ollama with the VISION model for image-only PDFs.

        Phase 5.1+: image-only PDFs no longer short-circuit to None — they are routed
        to the vision model. Text-layer PDFs route to the text model (fast path).
        """
        backend, mock_client = _make_backend()
        mock_client.chat.return_value = SimpleNamespace(
            message=SimpleNamespace(content=_VALID_JSON)
        )

        backend.analyze_invoice(image_only_pdf)

        # ollama.chat WAS called with the VISION model
        mock_client.chat.assert_called_once()
        call_kwargs = mock_client.chat.call_args.kwargs
        assert call_kwargs["model"] == "qwen2.5vl:7b"
        # vision path sends images
        assert call_kwargs["messages"][1].get("images") is not None

    def test_analyze_invoice_returns_metadata_on_valid_llm_response(
        self, text_pdf: Path
    ) -> None:
        """Valid LLM JSON response must be parsed into InvoiceMetadata."""
        backend, mock_client = _make_backend()
        mock_client.chat.return_value = SimpleNamespace(
            message=SimpleNamespace(content=_VALID_JSON)
        )

        result = backend.analyze_invoice(text_pdf)

        assert isinstance(result, InvoiceMetadata)
        assert result.is_invoice is True
        assert result.company_raw == "Acme SAS"

    def test_analyze_invoice_returns_none_on_validation_error(
        self, text_pdf: Path
    ) -> None:
        """Malformed LLM JSON must return None without raising ValidationError.

        This is the Pitfall 2 ~6% safety net (T-03-01-01).
        """
        backend, mock_client = _make_backend()
        mock_client.chat.return_value = SimpleNamespace(
            message=SimpleNamespace(content='{"oops": true}')
        )

        result = backend.analyze_invoice(text_pdf)

        assert result is None

    def test_analyze_invoice_passes_keep_alive_option(self, text_pdf: Path) -> None:
        """keep_alive="10m" must be included in options to prevent cold starts."""
        backend, mock_client = _make_backend()
        mock_client.chat.return_value = SimpleNamespace(
            message=SimpleNamespace(content=_VALID_JSON)
        )

        backend.analyze_invoice(text_pdf)

        call_kwargs = mock_client.chat.call_args.kwargs
        assert call_kwargs["options"]["keep_alive"] == "10m"

    def test_analyze_invoice_passes_temperature_zero(self, text_pdf: Path) -> None:
        """temperature=0.0 must be set for deterministic structured output."""
        backend, mock_client = _make_backend()
        mock_client.chat.return_value = SimpleNamespace(
            message=SimpleNamespace(content=_VALID_JSON)
        )

        backend.analyze_invoice(text_pdf)

        call_kwargs = mock_client.chat.call_args.kwargs
        assert call_kwargs["options"]["temperature"] == 0.0

    def test_analyze_invoice_passes_format_schema(self, text_pdf: Path) -> None:
        """format= must be InvoiceMetadata.model_json_schema() dict."""
        backend, mock_client = _make_backend()
        mock_client.chat.return_value = SimpleNamespace(
            message=SimpleNamespace(content=_VALID_JSON)
        )

        backend.analyze_invoice(text_pdf)

        call_kwargs = mock_client.chat.call_args.kwargs
        format_arg = call_kwargs["format"]
        expected_schema = InvoiceMetadata.model_json_schema()
        assert isinstance(format_arg, dict)
        # Both must have the same top-level keys
        assert set(format_arg.keys()) == set(expected_schema.keys())


class TestHealthCheck:
    def test_health_check_raises_unavailable_when_list_fails(self) -> None:
        """Exception from client.list() must become OllamaUnavailableError."""
        backend, mock_client = _make_backend()
        mock_client.list.side_effect = Exception("connection refused")

        with pytest.raises(OllamaUnavailableError):
            backend.health_check()

    def test_health_check_raises_model_missing_when_model_absent(self) -> None:
        """Missing model must raise OllamaModelMissingError with pull hint."""
        backend, mock_client = _make_backend()
        mock_client.list.return_value = SimpleNamespace(
            models=[SimpleNamespace(model="other-model:latest")]
        )

        with pytest.raises(OllamaModelMissingError, match="ollama pull"):
            backend.health_check()

    def test_health_check_succeeds_when_model_present(self) -> None:
        """No exception when both text + vision models are in the list."""
        backend, mock_client = _make_backend()
        mock_client.list.return_value = SimpleNamespace(
            models=[
                SimpleNamespace(model="qwen2.5:7b"),
                SimpleNamespace(model="qwen2.5vl:7b"),
            ]
        )

        backend.health_check()  # must not raise

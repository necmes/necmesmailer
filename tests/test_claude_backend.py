"""Unit tests for ClaudeBackend — mocked anthropic.Anthropic.

Covers:
- messages.parse() called with output_format=InvoiceMetadata (no extra_headers)
- PDF sent as base64 document block with correct media_type
- PDFs over 20 MB are skipped without calling the API
- parsed_output is returned directly
- health_check raises ClaudeAuthError on AuthenticationError
- health_check succeeds with valid key
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest

from sparkcli.llm.backend import ClaudeAuthError
from sparkcli.llm.claude_backend import ClaudeBackend
from sparkcli.llm.types import InvoiceMetadata

_VALID_METADATA = InvoiceMetadata(
    is_invoice=True,
    document_type="invoice",
    company_raw="Acme SAS",
    company_normalized="Acme",
    invoice_date="2026-05-12",
    raw_date="12/05/2026",
    date_ambiguous=False,
    confidence=0.95,
    reasoning="Document contains invoice number and total.",
)


def _make_backend() -> tuple[ClaudeBackend, MagicMock]:
    """Return (backend, mock_client) with anthropic.Anthropic patched."""
    with patch("sparkcli.llm.claude_backend.anthropic.Anthropic") as mock_cls:
        mock_client = MagicMock()
        mock_cls.return_value = mock_client
        backend = ClaudeBackend(api_key="sk-test", model="claude-haiku-4-5")
    backend._client = mock_client
    return backend, mock_client


def _make_auth_error() -> "anthropic.AuthenticationError":
    """Build an anthropic.AuthenticationError instance for use as side_effect."""
    import anthropic

    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = 401
    mock_resp.headers = httpx.Headers({})
    mock_resp.text = '{"error": "auth"}'
    mock_resp.request = MagicMock()
    return anthropic.AuthenticationError(
        "Unauthorized", response=mock_resp, body={"error": "auth"}
    )


class TestAnalyzeInvoice:
    def test_analyze_invoice_uses_messages_parse_with_output_format(
        self, text_pdf: Path
    ) -> None:
        """messages.parse must be called with output_format=InvoiceMetadata and no extra_headers."""
        backend, mock_client = _make_backend()
        mock_client.messages.parse.return_value = SimpleNamespace(
            parsed_output=_VALID_METADATA
        )

        backend.analyze_invoice(text_pdf)

        mock_client.messages.parse.assert_called_once()
        call_kwargs = mock_client.messages.parse.call_args.kwargs
        assert "output_format" in call_kwargs
        assert call_kwargs["output_format"] is InvoiceMetadata
        # Quality gate: no beta header
        assert "extra_headers" not in call_kwargs

    def test_analyze_invoice_sends_pdf_as_base64_document_block(
        self, text_pdf: Path
    ) -> None:
        """PDF must be sent as a document content block with base64 source."""
        backend, mock_client = _make_backend()
        mock_client.messages.parse.return_value = SimpleNamespace(
            parsed_output=_VALID_METADATA
        )

        backend.analyze_invoice(text_pdf)

        call_kwargs = mock_client.messages.parse.call_args.kwargs
        messages = call_kwargs["messages"]
        assert len(messages) == 1
        content = messages[0]["content"]
        # First content item must be a document block
        doc_block = content[0]
        assert doc_block["type"] == "document"
        source = doc_block["source"]
        assert source["type"] == "base64"
        assert source["media_type"] == "application/pdf"

    def test_analyze_invoice_skips_pdf_over_20mb(self, tmp_path: Path) -> None:
        """PDFs over 20 MB must be skipped without calling messages.parse."""
        # Create a sparse file of 21 MB (T-03-01-05)
        large_pdf = tmp_path / "large.pdf"
        large_pdf.write_bytes(b"%PDF-1.4\n" + b"\x00" * (21 * 1024 * 1024))

        backend, mock_client = _make_backend()

        result = backend.analyze_invoice(large_pdf)

        assert result is None
        mock_client.messages.parse.assert_not_called()

    def test_analyze_invoice_returns_parsed_output(self, text_pdf: Path) -> None:
        """analyze_invoice must return the exact InvoiceMetadata from parsed_output."""
        backend, mock_client = _make_backend()
        mock_client.messages.parse.return_value = SimpleNamespace(
            parsed_output=_VALID_METADATA
        )

        result = backend.analyze_invoice(text_pdf)

        assert result is _VALID_METADATA


class TestHealthCheck:
    def test_health_check_raises_claude_auth_error_on_auth_failure(self) -> None:
        """AuthenticationError from messages.create must become ClaudeAuthError."""
        backend, mock_client = _make_backend()
        mock_client.messages.create.side_effect = _make_auth_error()

        with pytest.raises(ClaudeAuthError):
            backend.health_check()

    def test_health_check_succeeds_with_valid_key(self) -> None:
        """No exception when messages.create returns successfully."""
        backend, mock_client = _make_backend()
        mock_client.messages.create.return_value = SimpleNamespace(id="msg_123")

        backend.health_check()  # must not raise

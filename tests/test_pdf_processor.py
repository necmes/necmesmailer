"""Unit tests for sparkcli.pdf.processor — PDF-01, PDF-02, PDF-03.

Tests use programmatically generated PDFs via conftest fixtures to avoid
committing binary test fixtures.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sparkcli.pdf import extract_text, is_image_only, read_bytes, render_page_png


class TestIsImageOnly:
    def test_is_image_only_true_for_empty_page(self, image_only_pdf: Path) -> None:
        """Empty PDF page has no text layer — should be classified as image-only."""
        assert is_image_only(image_only_pdf) is True

    def test_is_image_only_false_for_text_page(self, tmp_path: Path) -> None:
        """PDF with a realistic invoice-like text string should NOT be image-only.

        The text must be comfortably above IMAGE_ONLY_THRESHOLD (50 chars stripped).
        """
        import fitz

        # 75+ chars stripped — well above the IMAGE_ONLY_THRESHOLD of 50
        invoice_text = "Facture n° 2026-001 / Acme SAS / Total HT: 99.99 EUR TVA 20% incluse"
        pdf_path = tmp_path / "invoice.pdf"
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), invoice_text)
        doc.save(str(pdf_path))
        doc.close()

        assert is_image_only(pdf_path) is False


class TestExtractText:
    def test_extract_text_returns_inserted_content(self, tmp_path: Path) -> None:
        """Extracted text must contain the string inserted during PDF creation."""
        import fitz

        pdf_path = tmp_path / "text_doc.pdf"
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), "Facture n° 2026-001 / Acme SAS / Total: 99.99 EUR")
        doc.save(str(pdf_path))
        doc.close()

        result = extract_text(pdf_path)
        assert "Acme SAS" in result


class TestRenderPagePng:
    def test_render_page_png_returns_bytes_with_png_magic(
        self, text_pdf: Path
    ) -> None:
        """Rendered PNG must start with the standard PNG magic bytes."""
        result = render_page_png(text_pdf)
        assert isinstance(result, bytes)
        assert result[:8] == b"\x89PNG\r\n\x1a\n"

    def test_render_page_png_invalid_page_raises_indexerror(
        self, text_pdf: Path
    ) -> None:
        """Requesting a non-existent page number must raise IndexError."""
        with pytest.raises(IndexError):
            render_page_png(text_pdf, page_num=999)


class TestReadBytes:
    def test_read_bytes_roundtrip(self, tmp_path: Path) -> None:
        """read_bytes must return the exact bytes written to disk."""
        known_bytes = b"%PDF-1.4\ntest content\n"
        pdf_path = tmp_path / "roundtrip.pdf"
        pdf_path.write_bytes(known_bytes)

        result = read_bytes(pdf_path)
        assert result == known_bytes

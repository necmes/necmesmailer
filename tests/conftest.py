"""Shared pytest fixtures for sparkCli test suite.

Provides programmatically generated minimal PDF fixtures for unit tests so
real binary fixtures do not need to be committed to version control.
"""

from __future__ import annotations

from pathlib import Path

import fitz
import pytest


def _make_text_pdf(
    tmp_path: Path,
    text: str = "Facture n° 2026-001 / Acme SAS / Total HT: 99.99 EUR TVA 20% incluse",
) -> Path:
    """Create a minimal single-page PDF with a text layer.

    Args:
        tmp_path: Pytest tmp_path directory to write into.
        text: Text string to insert on the page.

    Returns:
        Path to the created PDF file.
    """
    pdf_path = tmp_path / "text_doc.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


def _make_image_only_pdf(tmp_path: Path) -> Path:
    """Create a minimal single-page PDF with no text layer (image-only simulation).

    Creates an empty page — PyMuPDF returns "" from get_text("text") for blank
    pages, which is the canonical simulation of image-only behavior for unit
    testing without committing real image bytes.

    Args:
        tmp_path: Pytest tmp_path directory to write into.

    Returns:
        Path to the created PDF file.
    """
    pdf_path = tmp_path / "image_only_doc.pdf"
    doc = fitz.open()
    doc.new_page()  # empty page — no text layer
    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


@pytest.fixture
def text_pdf(tmp_path: Path) -> Path:
    """Pytest fixture: minimal PDF with a text layer."""
    return _make_text_pdf(tmp_path)


@pytest.fixture
def image_only_pdf(tmp_path: Path) -> Path:
    """Pytest fixture: minimal PDF with no text layer (image-only simulation)."""
    return _make_image_only_pdf(tmp_path)

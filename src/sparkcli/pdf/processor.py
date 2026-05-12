"""PDF processing utilities for sparkCli.

Requirements satisfied: PDF-01 (text extraction), PDF-02 (image-only detection),
PDF-03 (page rendering for Ollama vision).

All functions are pure (no side effects, no state). They accept pathlib.Path and
wrap fitz.open() inside a context manager to ensure document handles are closed.
Malformed PDFs raise PdfReadError (T-03-01-04 mitigation) rather than propagating
raw fitz or OS exceptions.
"""

from __future__ import annotations

from pathlib import Path

import fitz  # PyMuPDF

# PDF-02: threshold below which a PDF is considered image-only.
# A real invoice has at least one date, company name, and amount — 50 chars is a
# conservative lower bound. Blank pages, scanned rasters, and watermark-only pages
# all fall below this. (Assumption A1 from research — tunable without changing tests.)
IMAGE_ONLY_THRESHOLD: int = 50


class PdfReadError(Exception):
    """Raised when a PDF file cannot be opened or parsed by PyMuPDF.

    T-03-01-04 mitigation: wraps fitz.FileDataError and other fitz exceptions so
    callers receive a typed exception instead of a raw C-extension traceback.
    """


def is_image_only(path: Path) -> bool:
    """Return True if the PDF has no meaningful text layer (PDF-02).

    Sums stripped text length across all pages. Returns True iff the total is
    below IMAGE_ONLY_THRESHOLD. Strips whitespace before counting to ignore
    whitespace-only text layers that some PDF generators emit.

    Args:
        path: Path to the PDF file.

    Returns:
        True if the PDF appears to be image-only (no extractable text).

    Raises:
        PdfReadError: if the file cannot be opened or parsed.
    """
    try:
        with fitz.open(str(path)) as doc:
            total = sum(len(page.get_text("text").strip()) for page in doc)
    except fitz.FileDataError as exc:
        raise PdfReadError(f"Cannot read PDF {path}: {exc}") from exc
    except Exception as exc:
        raise PdfReadError(f"Unexpected error reading PDF {path}: {exc}") from exc
    return total < IMAGE_ONLY_THRESHOLD


def extract_text(path: Path) -> str:
    """Extract all text content from a PDF (all pages concatenated) (PDF-01).

    Args:
        path: Path to the PDF file.

    Returns:
        Concatenated text from all pages, joined with newlines.

    Raises:
        PdfReadError: if the file cannot be opened or parsed.
    """
    try:
        with fitz.open(str(path)) as doc:
            return "\n".join(page.get_text("text") for page in doc)
    except fitz.FileDataError as exc:
        raise PdfReadError(f"Cannot read PDF {path}: {exc}") from exc
    except Exception as exc:
        raise PdfReadError(f"Unexpected error reading PDF {path}: {exc}") from exc


def render_page_png(path: Path, page_num: int = 0, dpi: int = 144) -> bytes:
    """Render a PDF page to PNG bytes at the given DPI (PDF-03).

    144 DPI (2x scale) is the recommended balance for Ollama vision — sufficient
    resolution for small text on invoices without excessive payload size.

    Args:
        path: Path to the PDF file.
        page_num: Zero-based page index to render (default 0).
        dpi: Rendering resolution in dots per inch (default 144).

    Returns:
        PNG-encoded image bytes (starts with PNG magic bytes \\x89PNG\\r\\n\\x1a\\n).

    Raises:
        PdfReadError: if the file cannot be opened or parsed.
        IndexError: if page_num is out of range for the document.
    """
    try:
        with fitz.open(str(path)) as doc:
            if page_num < 0 or page_num >= len(doc):
                raise IndexError(
                    f"page_num={page_num} out of range for {path} "
                    f"({len(doc)} page(s))"
                )
            matrix = fitz.Matrix(dpi / 72.0, dpi / 72.0)
            page = doc[page_num]
            pix = page.get_pixmap(matrix=matrix)
            return pix.tobytes("png")
    except IndexError:
        raise
    except fitz.FileDataError as exc:
        raise PdfReadError(f"Cannot read PDF {path}: {exc}") from exc
    except Exception as exc:
        raise PdfReadError(f"Unexpected error reading PDF {path}: {exc}") from exc


def read_bytes(path: Path) -> bytes:
    """Read raw PDF bytes from disk.

    Thin wrapper around Path.read_bytes() provided for symmetric backend code —
    ClaudeBackend uses this to obtain the full PDF bytes for base64 encoding.

    Args:
        path: Path to the PDF file.

    Returns:
        Raw file bytes.
    """
    return path.read_bytes()

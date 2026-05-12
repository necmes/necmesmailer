"""sparkcli.pdf — PDF processing utilities (PDF-01, PDF-02, PDF-03)."""

from sparkcli.pdf.processor import (
    IMAGE_ONLY_THRESHOLD,
    PdfReadError,
    extract_text,
    is_image_only,
    read_bytes,
    render_page_png,
)

__all__ = [
    "IMAGE_ONLY_THRESHOLD",
    "PdfReadError",
    "extract_text",
    "is_image_only",
    "read_bytes",
    "render_page_png",
]

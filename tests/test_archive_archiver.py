"""Unit tests for sparkcli.archive.archiver — FileArchiver atomic write + collision + cleanup.

Requirements: NAME-03, NAME-04
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from unittest.mock import patch

import pytest

from sparkcli.archive.archiver import FileArchiver


@pytest.fixture()
def src_pdf(tmp_path: Path) -> Path:
    """Create a small fake source PDF file."""
    p = tmp_path / "source.pdf"
    p.write_bytes(b"%PDF-1.4 fake content for testing")
    return p


def test_archive_first_write_succeeds(tmp_path: Path, src_pdf: Path):
    """First archive call writes to <stem>.pdf and returns that path."""
    archiver = FileArchiver()
    dest_dir = tmp_path / "dest"
    result = archiver.archive(src_pdf, dest_dir, "2026-05-12 Acme Corp")
    assert result == dest_dir / "2026-05-12 Acme Corp.pdf"
    assert result.exists()
    assert result.read_bytes() == src_pdf.read_bytes()


def test_archive_collision_uses_suffix_2(tmp_path: Path, src_pdf: Path):
    """When <stem>.pdf already exists, archive writes to <stem> (2).pdf."""
    archiver = FileArchiver()
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    # Pre-create the target with a sentinel byte
    sentinel = b"\xde\xad\xbe\xef"
    (dest_dir / "2026-05-12 Acme Corp.pdf").write_bytes(sentinel)

    result = archiver.archive(src_pdf, dest_dir, "2026-05-12 Acme Corp")

    assert result == dest_dir / "2026-05-12 Acme Corp (2).pdf"
    assert result.exists()
    # Original sentinel byte must be unchanged (O_EXCL proof)
    assert (dest_dir / "2026-05-12 Acme Corp.pdf").read_bytes() == sentinel


def test_archive_collision_chain_to_3(tmp_path: Path, src_pdf: Path):
    """When both <stem>.pdf and <stem> (2).pdf exist, archive writes <stem> (3).pdf."""
    archiver = FileArchiver()
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    (dest_dir / "Test Stem.pdf").write_bytes(b"x")
    (dest_dir / "Test Stem (2).pdf").write_bytes(b"x")

    result = archiver.archive(src_pdf, dest_dir, "Test Stem")
    assert result == dest_dir / "Test Stem (3).pdf"
    assert result.exists()


def test_archive_creates_parent_dirs(tmp_path: Path, src_pdf: Path):
    """archive() must create nested dest_dir with parents=True."""
    archiver = FileArchiver()
    dest_dir = tmp_path / "a" / "b" / "c"
    assert not dest_dir.exists()

    result = archiver.archive(src_pdf, dest_dir, "Invoice")
    assert dest_dir.is_dir()
    assert result.exists()


def test_archive_file_mode_0o644(tmp_path: Path, src_pdf: Path):
    """Written file must have mode 0o644."""
    archiver = FileArchiver()
    dest_dir = tmp_path / "dest"
    result = archiver.archive(src_pdf, dest_dir, "Invoice")
    file_mode = stat.S_IMODE(os.stat(result).st_mode)
    assert file_mode == 0o644


def test_archive_partial_write_cleanup(tmp_path: Path, src_pdf: Path, monkeypatch):
    """On mid-write OSError, the partial destination file must be unlinked."""
    archiver = FileArchiver()
    dest_dir = tmp_path / "dest"
    dest_path = dest_dir / "Invoice.pdf"

    # Monkeypatch os.write to raise OSError on first call
    original_write = os.write
    call_count = 0

    def failing_write(fd: int, data: bytes) -> int:
        nonlocal call_count
        call_count += 1
        raise OSError("Simulated disk full")

    monkeypatch.setattr(os, "write", failing_write)

    with pytest.raises(OSError, match="Simulated disk full"):
        archiver.archive(src_pdf, dest_dir, "Invoice")

    # Partial file must have been cleaned up
    assert not dest_path.exists()


def test_archive_99_cap_raises_runtime_error(tmp_path: Path, src_pdf: Path):
    """After exhausting max_attempts slots, archive() raises RuntimeError."""
    archiver = FileArchiver()
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()

    stem = "Overflow Test"
    # Pre-create all 99 slots: <stem>.pdf and <stem> (2).pdf ... <stem> (99).pdf
    (dest_dir / f"{stem}.pdf").write_bytes(b"x")
    for n in range(2, 100):
        (dest_dir / f"{stem} ({n}).pdf").write_bytes(b"x")

    with pytest.raises(RuntimeError, match="exhausted"):
        archiver.archive(src_pdf, dest_dir, stem, max_attempts=99)


def test_archive_bytes_round_trip(tmp_path: Path):
    """Bytes written to disk must be identical to source bytes."""
    # Use a slightly larger payload to exercise chunked copy
    src = tmp_path / "big.pdf"
    src.write_bytes(bytes(range(256)) * 500)  # 128 KB of varied bytes

    archiver = FileArchiver()
    result = archiver.archive(src, tmp_path / "dest", "Big File")
    assert result.read_bytes() == src.read_bytes()

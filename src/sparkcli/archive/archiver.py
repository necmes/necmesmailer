"""sparkcli archive — atomic collision-safe file writer (NAME-03, NAME-04)."""

from __future__ import annotations

import os
from pathlib import Path

_COPY_CHUNK_BYTES = 65536
_FILE_MODE = 0o644


class FileArchiver:
    """Atomic, collision-safe PDF archiver.

    Uses os.O_CREAT|os.O_EXCL|os.O_WRONLY to guarantee no silent overwrite at
    the OS level. On collision, appends ' (2)', ' (3)', etc. up to max_attempts.
    Cleans up partial writes on mid-stream errors (Pitfall 7).
    """

    def archive(
        self,
        src_pdf: Path,
        dest_dir: Path,
        stem: str,
        *,
        max_attempts: int = 99,
    ) -> Path:
        """Copy src_pdf to dest_dir/<stem>.pdf atomically.

        On collision, tries dest_dir/<stem> (2).pdf, dest_dir/<stem> (3).pdf, etc.

        Args:
            src_pdf: Source PDF path to copy.
            dest_dir: Destination directory (created if absent, parents=True).
            stem: Filename stem without extension (e.g. '2026-05-12 Acme Corp').
            max_attempts: Maximum number of suffix slots to try before raising.

        Returns:
            Path where the file was successfully written.

        Raises:
            RuntimeError: If all max_attempts suffix slots are occupied.
            OSError: On read errors or mid-write failures (partial file cleaned up).
        """
        dest_dir.mkdir(parents=True, exist_ok=True)
        candidate = dest_dir / f"{stem}.pdf"
        if self._try_write(src_pdf, candidate):
            return candidate
        for n in range(2, max_attempts + 1):
            candidate = dest_dir / f"{stem} ({n}).pdf"
            if self._try_write(src_pdf, candidate):
                return candidate
        raise RuntimeError(
            f"FileArchiver: exhausted {max_attempts} suffix slots for stem={stem!r} in {dest_dir}"
        )

    def _try_write(self, src_pdf: Path, dest_path: Path) -> bool:
        """Attempt atomic write of src_pdf to dest_path.

        Returns True on success, False if dest_path already exists (FileExistsError).
        Re-raises any other exception after unlinking the partial destination.
        """
        try:
            fd = os.open(
                str(dest_path),
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                _FILE_MODE,
            )
        except FileExistsError:
            return False
        try:
            with src_pdf.open("rb") as src:
                while chunk := src.read(_COPY_CHUNK_BYTES):
                    os.write(fd, chunk)
        except Exception:
            # Partial write cleanup (NAME-03 / Pitfall 7)
            try:
                os.close(fd)
            except OSError:
                pass
            dest_path.unlink(missing_ok=True)
            raise
        os.close(fd)
        return True

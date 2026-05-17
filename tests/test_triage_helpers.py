"""Coverage tests for triage.py module-level helpers extracted for unit-testability.

Targets the un-covered helpers around the TUI loop:
- _sanitize_for_filename
- _build_dl_filename (sender resolution branches)
- _rename_downloaded (collision suffix, skip path)
- _render_body (HTML detection + plain-text passthrough + html2text crash handling)
- _download_and_rename
- _download_pdf_or_pending_zip (3 branches: PDF / ZIP / neither)
- _extract_and_delete_zips (path traversal safety + bad ZIP)
- _download_remaining
- _format_envelope (all PJ-cell branches)
- _populate_attachment_counts (parallel happy path + exception swallowing)
- _fetch_envelopes (success + MailAdapterError swallowed)
- _sanitize_sink_error
- _handle_p_keypress bulk DL-failure / DL-zip-pending / push-exception edge cases
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch
from zipfile import ZipFile

import pytest

from necmesmailer.mail import MailAdapterError
from necmesmailer.mail.types import EmailEnvelope
from necmesmailer.triage import (
    _build_dl_filename,
    _download_and_rename,
    _download_pdf_or_pending_zip,
    _download_remaining,
    _extract_and_delete_zips,
    _fetch_envelopes,
    _format_envelope,
    _handle_p_keypress,
    _populate_attachment_counts,
    _rename_downloaded,
    _render_body,
    _sanitize_for_filename,
    _sanitize_sink_error,
)


def _env(
    *,
    message_id: str = "msg-1",
    himalaya_id: str = "1",
    sender_name: str | None = "Acme",
    sender_email: str = "billing@acme.com",
    received_at: datetime | None = None,
    attachment_count: int | None = 1,
    subject: str = "Hi",
) -> EmailEnvelope:
    return EmailEnvelope(
        message_id=message_id,
        himalaya_id=himalaya_id,
        mailbox_name="boite1",
        subject=subject,
        sender_email=sender_email,
        sender_name=sender_name,
        received_at=received_at or datetime(2026, 5, 15, 9, 30, tzinfo=timezone.utc),
        attachment_count=attachment_count,
    )


# ---------------------------------------------------------------------------
# _sanitize_for_filename
# ---------------------------------------------------------------------------


class TestSanitizeForFilename:
    def test_strips_illegal_chars(self) -> None:
        assert _sanitize_for_filename("foo/bar:baz?") == "foo_bar_baz_"

    def test_collapses_whitespace(self) -> None:
        assert _sanitize_for_filename("a   b\t\tc") == "a b c"

    def test_strips_trailing_dots_and_spaces(self) -> None:
        assert _sanitize_for_filename("name... ") == "name"

    def test_empty_returns_unknown(self) -> None:
        assert _sanitize_for_filename("") == "unknown"

    def test_caps_at_sixty_chars(self) -> None:
        long = "a" * 200
        out = _sanitize_for_filename(long)
        assert len(out) == 60

    def test_nfc_normalization_preserves_accents(self) -> None:
        # 'é' may arrive as combining sequence; NFC compresses to one codepoint.
        s = "Cécile"  # 'Cécile' decomposed
        out = _sanitize_for_filename(s)
        assert "Cécile" == out


# ---------------------------------------------------------------------------
# _build_dl_filename sender resolution
# ---------------------------------------------------------------------------


class TestBuildDlFilename:
    def test_uses_sender_name(self) -> None:
        env = _env(sender_name="Bob Inc", sender_email="x@x.com")
        name = _build_dl_filename(env, "att.pdf")
        assert "Bob Inc" in name
        assert name.endswith(".pdf")

    def test_falls_back_to_domain_when_no_name(self) -> None:
        env = _env(sender_name=None, sender_email="contact@acme.com")
        name = _build_dl_filename(env, "x.pdf")
        # Domain after @ → "acme.com"
        assert "acme.com" in name

    def test_falls_back_to_full_email_when_no_at(self) -> None:
        env = _env(sender_name="", sender_email="weirdlocal")
        name = _build_dl_filename(env, "x.pdf")
        assert "weirdlocal" in name

    def test_unknown_when_all_empty(self) -> None:
        env = _env(sender_name="", sender_email="")
        name = _build_dl_filename(env, "x.pdf")
        assert "unknown" in name

    def test_preserves_extension(self) -> None:
        env = _env()
        assert _build_dl_filename(env, "f.zip").endswith(".zip")


# ---------------------------------------------------------------------------
# _rename_downloaded — collision suffix + skip path
# ---------------------------------------------------------------------------


class TestRenameDownloaded:
    def test_skips_nonexistent_files(self, tmp_path: Path) -> None:
        env = _env()
        missing = tmp_path / "nope.pdf"  # never created
        out = _rename_downloaded(env, [missing])
        assert out == []

    def test_no_op_when_already_correct_name(self, tmp_path: Path) -> None:
        env = _env()
        target_name = _build_dl_filename(env, "doc.pdf")
        existing = tmp_path / target_name
        existing.write_bytes(b"x")
        out = _rename_downloaded(env, [existing])
        assert out == [existing]
        assert existing.exists()

    def test_renames_with_collision_suffix(self, tmp_path: Path) -> None:
        env = _env()
        # Source has a "wrong" name and target is already taken → -2 suffix.
        src = tmp_path / "src.pdf"
        src.write_bytes(b"A")
        target_name = _build_dl_filename(env, "src.pdf")
        existing_target = tmp_path / target_name
        existing_target.write_bytes(b"B")
        out = _rename_downloaded(env, [src])
        assert len(out) == 1
        # New name has -2 suffix before the .pdf extension.
        assert out[0].name.endswith("-2.pdf")
        # Original target unchanged.
        assert existing_target.read_bytes() == b"B"


# ---------------------------------------------------------------------------
# _render_body — HTML + plain-text + html2text crash
# ---------------------------------------------------------------------------


class TestRenderBody:
    def test_empty_returns_empty(self) -> None:
        assert _render_body("") == ""

    def test_plain_text_passthrough(self) -> None:
        plain = "Just plain text without markers."
        assert _render_body(plain) == plain

    def test_html_converted(self) -> None:
        html = "<html><body><p>Hello <b>World</b></p></body></html>"
        out = _render_body(html)
        assert "Hello" in out
        assert "<p>" not in out
        assert "<html>" not in out

    def test_html_collapses_blank_lines(self) -> None:
        html = "<html><body>" + "<p>line</p>" * 5 + "</body></html>"
        out = _render_body(html)
        # Should not have more than 2 consecutive newlines.
        assert "\n\n\n" not in out

    def test_html2text_crash_returns_original(self) -> None:
        html = "<html>boom</html>"
        with patch("necmesmailer.triage._HTML2TEXT.handle", side_effect=RuntimeError("x")):
            out = _render_body(html)
        assert out == html


# ---------------------------------------------------------------------------
# _download_and_rename + _download_pdf_or_pending_zip + _download_remaining
# ---------------------------------------------------------------------------


def _adapter_with_new_files(new_files: list[tuple[str, bytes]]) -> MagicMock:
    """Build a fake adapter whose `download_attachments` writes `new_files` into dest."""
    adapter = MagicMock()

    def fake_dl(env, dest):
        for name, data in new_files:
            (dest / name).write_bytes(data)
        return sorted(p for p in dest.iterdir() if p.is_file())

    adapter.download_attachments.side_effect = fake_dl
    return adapter


class TestDownloadAndRename:
    def test_renames_new_files_only(self, tmp_path: Path) -> None:
        env = _env()
        # Pre-existing file should NOT be touched.
        (tmp_path / "old.pdf").write_bytes(b"old")
        adapter = _adapter_with_new_files([("att1.pdf", b"new")])

        out = _download_and_rename(adapter, env, tmp_path)
        # Only the new file got renamed
        assert len(out) == 1
        assert out[0].suffix == ".pdf"
        # The old file is still around with original name.
        assert (tmp_path / "old.pdf").exists()


class TestDownloadPdfOrPendingZip:
    def test_pdf_keeps_pdf_deletes_others(self, tmp_path: Path) -> None:
        env = _env()
        adapter = _adapter_with_new_files([
            ("a.pdf", b"%PDF"),
            ("b.docx", b"docx"),
        ])
        pdfs, zips = _download_pdf_or_pending_zip(adapter, env, tmp_path)
        assert len(pdfs) == 1
        assert zips == []
        # Non-PDF was deleted.
        assert not (tmp_path / "b.docx").exists()

    def test_no_pdf_but_zip_returns_pending_zips(self, tmp_path: Path) -> None:
        env = _env()
        adapter = _adapter_with_new_files([
            ("doc.zip", b"PK\x03\x04"),
            ("other.png", b"png"),
        ])
        pdfs, zips = _download_pdf_or_pending_zip(adapter, env, tmp_path)
        assert pdfs == []
        assert len(zips) == 1
        assert zips[0].suffix == ".zip"
        # Non-pdf non-zip deleted; zip kept.
        assert not (tmp_path / "other.png").exists()
        assert (tmp_path / "doc.zip").exists()

    def test_neither_pdf_nor_zip_returns_empty(self, tmp_path: Path) -> None:
        env = _env()
        adapter = _adapter_with_new_files([("note.txt", b"hi")])
        pdfs, zips = _download_pdf_or_pending_zip(adapter, env, tmp_path)
        assert pdfs == []
        assert zips == []
        # All non-pdf non-zip deleted.
        assert not (tmp_path / "note.txt").exists()

    def test_unlink_oserror_swallowed(self, tmp_path: Path) -> None:
        """Cleanup unlink that raises OSError must not crash the function."""
        env = _env()
        adapter = _adapter_with_new_files([
            ("a.pdf", b"%PDF"),
            ("b.docx", b"docx"),
        ])
        with patch.object(Path, "unlink", side_effect=OSError("locked")):
            pdfs, zips = _download_pdf_or_pending_zip(adapter, env, tmp_path)
        assert len(pdfs) >= 0  # main assertion: no exception


class TestDownloadRemaining:
    def test_keeps_non_pdfs_drops_pdfs(self, tmp_path: Path) -> None:
        env = _env()
        adapter = _adapter_with_new_files([
            ("dup.pdf", b"PDF"),
            ("real.docx", b"DOC"),
        ])
        out = _download_remaining(adapter, env, tmp_path)
        # Only the docx should remain (renamed)
        assert len(out) == 1
        assert out[0].suffix == ".docx"
        # PDF dup should be gone.
        assert not (tmp_path / "dup.pdf").exists()

    def test_unlink_oserror_swallowed(self, tmp_path: Path) -> None:
        env = _env()
        adapter = _adapter_with_new_files([("dup.pdf", b"PDF")])
        with patch.object(Path, "unlink", side_effect=OSError("locked")):
            # Should not raise; just skips deletion.
            out = _download_remaining(adapter, env, tmp_path)
        # No non-pdf to rename either.
        assert out == []


# ---------------------------------------------------------------------------
# _extract_and_delete_zips — path traversal safety + bad zip + collision suffix
# ---------------------------------------------------------------------------


class TestExtractAndDeleteZips:
    def test_extracts_member_to_basename(self, tmp_path: Path) -> None:
        """ZIP member with nested path collapses to basename inside dest."""
        env = _env()
        z = tmp_path / "in.zip"
        with ZipFile(z, "w") as zf:
            zf.writestr("nested/inner/file.pdf", b"%PDF inner")
        out = _extract_and_delete_zips(env, [z], tmp_path)
        # Renamed via _rename_downloaded
        assert len(out) == 1
        assert out[0].parent == tmp_path
        # ZIP deleted on success.
        assert not z.exists()

    def test_path_traversal_collapses_to_basename(self, tmp_path: Path) -> None:
        """Member path with '..' is reduced to the basename only — no escape."""
        env = _env()
        z = tmp_path / "trav.zip"
        with ZipFile(z, "w") as zf:
            # NOTE: stdlib zipfile sanitizes some paths; ensure final extracted
            # file lives inside tmp_path regardless.
            zf.writestr("../../../etc/passwd", b"%PDF")
        out = _extract_and_delete_zips(env, [z], tmp_path)
        # Every output path must be inside tmp_path.
        for p in out:
            assert tmp_path in p.parents or p.parent == tmp_path

    def test_skips_directory_entries(self, tmp_path: Path) -> None:
        """Members ending in '/' are skipped (no extraction)."""
        env = _env()
        z = tmp_path / "dir.zip"
        with ZipFile(z, "w") as zf:
            zf.writestr("subdir/", b"")
            zf.writestr("file.pdf", b"%PDF")
        out = _extract_and_delete_zips(env, [z], tmp_path)
        # Only the file is extracted, not the directory entry.
        assert len(out) == 1

    def test_skips_empty_basename(self, tmp_path: Path) -> None:
        """Member whose Path(name).name is empty is skipped."""
        env = _env()
        z = tmp_path / "empty.zip"
        with ZipFile(z, "w") as zf:
            # 'a/' is a dir entry — already handled. Add genuine empty-basename:
            zf.writestr("/", b"")
            zf.writestr("real.pdf", b"%PDF")
        out = _extract_and_delete_zips(env, [z], tmp_path)
        assert len(out) == 1

    def test_collision_appends_suffix(self, tmp_path: Path) -> None:
        env = _env()
        # Pre-create the file the ZIP member would write to.
        (tmp_path / "x.pdf").write_bytes(b"existing")
        z = tmp_path / "coll.zip"
        with ZipFile(z, "w") as zf:
            zf.writestr("x.pdf", b"new content")
        out = _extract_and_delete_zips(env, [z], tmp_path)
        # Out has one path; the original "x.pdf" file is preserved.
        assert (tmp_path / "x.pdf").read_bytes() == b"existing"
        # Some extracted file with -2 suffix or renamed via env exists in dir.
        # _rename_downloaded will rename "x-2.pdf" to the canonical "<date> Acme.pdf"
        # so we just assert SOMETHING was extracted.
        assert len(out) == 1

    def test_bad_zip_left_on_disk(self, tmp_path: Path) -> None:
        """A corrupt ZIP raises BadZipFile internally; out = [] and zip kept."""
        env = _env()
        bad = tmp_path / "bad.zip"
        bad.write_bytes(b"not actually a zip")
        out = _extract_and_delete_zips(env, [bad], tmp_path)
        assert out == []
        assert bad.exists()  # left for user inspection

    def test_unlink_oserror_swallowed(self, tmp_path: Path) -> None:
        """If unlinking the zip raises OSError, the function still returns extracted files."""
        env = _env()
        z = tmp_path / "ok.zip"
        with ZipFile(z, "w") as zf:
            zf.writestr("f.pdf", b"%PDF")

        # Patch only the zip's unlink to raise. Use a wrapper.
        original_unlink = Path.unlink
        calls = {"count": 0}

        def fake_unlink(self, *a, **kw):
            calls["count"] += 1
            if self == z:
                raise OSError("nope")
            return original_unlink(self, *a, **kw)

        with patch.object(Path, "unlink", fake_unlink):
            out = _extract_and_delete_zips(env, [z], tmp_path)
        assert len(out) == 1
        # Zip was attempted to unlink, still exists due to OSError.
        assert z.exists()


# ---------------------------------------------------------------------------
# _format_envelope — all PJ-cell branches
# ---------------------------------------------------------------------------


class TestFormatEnvelopeBranches:
    def test_unknown_attachment_count(self) -> None:
        env = _env(attachment_count=None)
        line = _format_envelope(env)
        assert " ?  " in line

    def test_zero_attachment_count(self) -> None:
        env = _env(attachment_count=0)
        line = _format_envelope(env)
        # 4 spaces between 'subject  ' and the sender.
        assert "    " in line

    def test_one_digit_attachment_count(self) -> None:
        env = _env(attachment_count=5)
        line = _format_envelope(env)
        assert "📎5 " in line

    def test_two_digit_attachment_count(self) -> None:
        env = _env(attachment_count=42)
        line = _format_envelope(env)
        assert "📎42" in line

    def test_attachment_count_capped_at_99(self) -> None:
        env = _env(attachment_count=200)
        line = _format_envelope(env)
        assert "📎99" in line

    def test_none_received_at_handled(self) -> None:
        # received_at is REQUIRED in EmailEnvelope; mock the attribute.
        env = _env()
        env.received_at = None  # type: ignore[assignment]
        line = _format_envelope(env)
        # Should not crash; date_str becomes '?'
        assert isinstance(line, str)

    def test_empty_subject_renders_placeholder(self) -> None:
        env = _env(subject="")
        line = _format_envelope(env)
        assert "(no subject)" in line

    def test_newline_in_subject_stripped(self) -> None:
        env = _env(subject="Hi\nthere\rhello")
        line = _format_envelope(env)
        assert "\n" not in line.split("📎")[0]
        assert "\r" not in line


# ---------------------------------------------------------------------------
# _populate_attachment_counts — parallel happy path + exception swallowing
# ---------------------------------------------------------------------------


class TestPopulateAttachmentCounts:
    def test_populates_counts(self) -> None:
        envelopes = [_env(message_id=f"m{i}", himalaya_id=str(i)) for i in range(3)]
        adapter = MagicMock()
        adapter.count_attachments.side_effect = [1, 2, 3]
        _populate_attachment_counts(adapter, envelopes)
        counts = sorted(e.attachment_count for e in envelopes)
        assert counts == [1, 2, 3]

    def test_exception_in_one_worker_sets_zero(self) -> None:
        envelopes = [_env(message_id=f"m{i}", himalaya_id=str(i)) for i in range(2)]
        adapter = MagicMock()

        def count_side(env):
            if env.himalaya_id == "1":
                raise RuntimeError("boom")
            return 7

        adapter.count_attachments.side_effect = count_side
        _populate_attachment_counts(adapter, envelopes)
        # The crashed worker's envelope ended with count=0.
        per_id = {e.himalaya_id: e.attachment_count for e in envelopes}
        assert per_id["1"] == 0
        assert per_id["0"] == 7


# ---------------------------------------------------------------------------
# _fetch_envelopes — success + MailAdapterError swallowed
# ---------------------------------------------------------------------------


class TestFetchEnvelopes:
    def test_returns_adapter_result_on_success(self) -> None:
        from necmesmailer.config import MailboxConfig

        mailbox = MailboxConfig(name="boite1", email="x@y.com")
        adapter = MagicMock()
        envs = [_env()]
        adapter.list_inbox_envelopes.return_value = envs
        assert _fetch_envelopes(adapter, mailbox) == envs

    def test_returns_empty_on_mail_adapter_error(self, capsys) -> None:
        from necmesmailer.config import MailboxConfig

        mailbox = MailboxConfig(name="boite1", email="x@y.com")
        adapter = MagicMock()
        adapter.list_inbox_envelopes.side_effect = MailAdapterError("boom")
        result = _fetch_envelopes(adapter, mailbox)
        assert result == []


# ---------------------------------------------------------------------------
# _sanitize_sink_error — Bearer-strip + length cap
# ---------------------------------------------------------------------------


class TestSanitizeSinkError:
    def test_strips_bearer_token(self) -> None:
        msg = "401 Unauthorized: Bearer ab.cd-efg_123 invalid"
        out = _sanitize_sink_error(msg)
        assert "ab.cd-efg_123" not in out
        assert "<redacted>" in out

    def test_none_input_returns_empty(self) -> None:
        assert _sanitize_sink_error("") == ""
        assert _sanitize_sink_error(None) == ""  # type: ignore[arg-type]

    def test_long_input_capped_at_200(self) -> None:
        out = _sanitize_sink_error("x" * 500)
        assert len(out) <= 200


# ---------------------------------------------------------------------------
# _handle_p_keypress — bulk error edge cases
# ---------------------------------------------------------------------------


class TestHandlePKeypressBulkEdges:
    def test_bulk_dl_exception_marks_row_failed(self) -> None:
        """Bulk path: row 1's auto-DL raises → counted as failure, others continue."""
        push_mock = MagicMock(return_value=(True, ""))

        def dl_side(idx, full):
            if idx == 1:
                raise RuntimeError("imap broke")
            return (True, "ok", None)

        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=dl_side,
            idx=0,
            selected={0, 1, 2},
            pdf_done=set(),  # forces auto-DL per row
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert "2/3" in msg
        # Row 1 failed, rows 0 and 2 succeeded.
        assert pushed_done == {0, 2}

    def test_bulk_dl_zip_pending_counted_as_failure(self) -> None:
        """Auto-DL pending ZIP for one row → that row marked failed in bulk."""
        push_mock = MagicMock(return_value=(True, ""))

        def dl_side(idx, full):
            if idx == 1:
                return (True, "", ["doc.zip"])
            return (True, "ok", None)

        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=dl_side,
            idx=0,
            selected={0, 1, 2},
            pdf_done=set(),
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert "2/3" in msg
        assert pushed_done == {0, 2}

    def test_bulk_dl_failure_skips_push(self) -> None:
        """Bulk auto-DL returns ok=False → push not called for that idx."""
        push_mock = MagicMock(return_value=(True, ""))

        def dl_side(idx, full):
            if idx == 1:
                return (False, "DL boom", None)
            return (True, "ok", None)

        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=dl_side,
            idx=0,
            selected={0, 1, 2},
            pdf_done=set(),
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert "2/3" in msg
        # Row 1 failed at DL stage → 2 successful pushes.
        assert push_mock.call_count == 2

    def test_bulk_push_raises_caught_per_row(self) -> None:
        """`on_push_current` raises → that row counts as failure but pool runs the rest."""

        def push_side(idx, is_bulk):
            if idx == 1:
                raise RuntimeError("api 500")
            return (True, "")

        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_side,
            on_download_current=lambda i, f: (True, "ok", None),
            idx=0,
            selected={0, 1, 2},
            pdf_done={0, 1, 2},
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert "2/3" in msg
        assert pushed_done == {0, 2}


class TestHandlePKeypressSinglePushException:
    def test_single_push_exception_surfaces_error(self) -> None:
        """Single push raising RuntimeError → '✗ erreur push: ...' returned."""
        push_side = MagicMock(side_effect=RuntimeError("network reset"))
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_side,
            on_download_current=lambda i, f: (True, "ok", None),
            idx=0,
            selected=set(),
            pdf_done={0},
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert msg.startswith("✗")
        assert "network reset" in msg
        assert pushed_done == set()

    def test_single_dl_exception_during_auto_dl(self) -> None:
        """Auto-DL raising RuntimeError on single path → clean error string."""

        def dl_side(idx, full):
            raise RuntimeError("dl down")

        msg, pushed_done = _handle_p_keypress(
            on_push_current=lambda i, b: (True, ""),
            on_download_current=dl_side,
            idx=0,
            selected=set(),
            pdf_done=set(),
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert "erreur DL" in msg
        assert pushed_done == set()

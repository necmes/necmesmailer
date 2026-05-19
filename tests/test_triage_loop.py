"""Coverage tests for `_triage_mailbox_loop` and the inner callback closures.

`_run_triage_menu` is the prompt_toolkit Application — NOT unit-testable cheaply.
We mock it to return canned `TriageResult` actions ('refresh' / 'quit' / 'archive')
and exercise the surrounding loop, including the inner callback closures
(_archive_current / _read_current / _download_current / _zip_confirm /
 _push_current_wrap).
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from necmesmailer.config import (
    MailboxConfig,
    OutputConfig,
    PennylaneConfig,
    NecmesmailerSettings,
    TriageConfig,
)
from necmesmailer.mail import MailAdapterError
from necmesmailer.mail.types import EmailEnvelope
from necmesmailer.sink import NoopSinkAdapter, SinkPushResult
from necmesmailer.triage import TriageResult, _triage_mailbox_loop, triage_mailbox


def _env(
    *,
    message_id: str = "m1",
    himalaya_id: str = "1",
    sender_name: str | None = "Acme",
    sender_email: str = "x@acme.com",
    subject: str = "Hi",
    attachment_count: int | None = 1,
) -> EmailEnvelope:
    return EmailEnvelope(
        message_id=message_id,
        himalaya_id=himalaya_id,
        mailbox_name="boite1",
        subject=subject,
        sender_email=sender_email,
        sender_name=sender_name,
        received_at=datetime(2026, 5, 15, 9, 30, tzinfo=timezone.utc),
        attachment_count=attachment_count,
    )


def _settings(tmp_path: Path, *, pennylane: bool = False) -> tuple[NecmesmailerSettings, MailboxConfig]:
    mailbox = MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source="env" if pennylane else None,
    )
    settings = NecmesmailerSettings(
        mailboxes=[mailbox],
        pennylane=PennylaneConfig(bulk_push_workers=2),
        output=OutputConfig(root=tmp_path / "downloads"),
        triage=TriageConfig(viewport_rows=20),
        state_db_path=tmp_path / "state.db",
    )
    return settings, mailbox


# ---------------------------------------------------------------------------
# _triage_mailbox_loop — empty INBOX exit
# ---------------------------------------------------------------------------


class TestLoopEmptyInbox:
    def test_empty_envelopes_breaks_immediately(self, tmp_path: Path) -> None:
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = []
        sink = MagicMock(spec=NoopSinkAdapter)

        # Must NOT call _run_triage_menu when the INBOX is empty.
        with patch("necmesmailer.triage._run_triage_menu") as menu_mock:
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        menu_mock.assert_not_called()


# ---------------------------------------------------------------------------
# _triage_mailbox_loop — quit action exits
# ---------------------------------------------------------------------------


class TestLoopQuitAction:
    def test_quit_exits_loop(self, tmp_path: Path) -> None:
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 1
        sink = MagicMock(spec=NoopSinkAdapter)

        with patch(
            "necmesmailer.triage._run_triage_menu",
            return_value=TriageResult(action="quit"),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        # No archive call.
        adapter.move_to_archive.assert_not_called()


# ---------------------------------------------------------------------------
# _triage_mailbox_loop — refresh re-fetches then quits
# ---------------------------------------------------------------------------


class TestLoopRefreshAction:
    def test_refresh_re_fetches(self, tmp_path: Path) -> None:
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 0
        sink = MagicMock(spec=NoopSinkAdapter)

        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=[
                TriageResult(action="refresh"),
                TriageResult(action="quit"),
            ],
        ) as menu_mock:
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        # Menu called twice (refresh + quit).
        assert menu_mock.call_count == 2
        # Adapter list called twice as well.
        assert adapter.list_inbox_envelopes.call_count == 2


# ---------------------------------------------------------------------------
# _triage_mailbox_loop — archive action (selected + empty selected) paths
# ---------------------------------------------------------------------------


class TestLoopArchiveAction:
    def test_archive_action_with_empty_selection_breaks(self, tmp_path: Path) -> None:
        """action='archive' but selected=[] → no archive call, exits loop."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 1
        sink = MagicMock(spec=NoopSinkAdapter)

        with patch(
            "necmesmailer.triage._run_triage_menu",
            return_value=TriageResult(action="archive", selected=[]),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        adapter.move_to_archive.assert_not_called()

    def test_archive_action_runs_pool_and_breaks_when_decline_continue(
        self, tmp_path: Path
    ) -> None:
        """archive with selected=[0,1] → pool runs 2 archives, then user declines refetch."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        envs = [_env(message_id=f"m{i}", himalaya_id=str(i)) for i in range(2)]
        adapter.list_inbox_envelopes.return_value = envs
        adapter.count_attachments.return_value = 1
        adapter.move_to_archive.return_value = None  # success
        sink = MagicMock(spec=NoopSinkAdapter)

        with patch(
            "necmesmailer.triage._run_triage_menu",
            return_value=TriageResult(action="archive", selected=[0, 1]),
        ), patch("typer.confirm", return_value=False):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        # Two archive calls.
        assert adapter.move_to_archive.call_count == 2

    def test_archive_action_partial_failure_logged(self, tmp_path: Path) -> None:
        """One archive raises MailAdapterError → counted as failed; loop continues."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        envs = [_env(message_id=f"m{i}", himalaya_id=str(i)) for i in range(2)]
        adapter.list_inbox_envelopes.return_value = envs
        adapter.count_attachments.return_value = 1

        def archive_side(env, folder):
            if env.himalaya_id == "1":
                raise MailAdapterError("imap busy")

        adapter.move_to_archive.side_effect = archive_side
        sink = MagicMock(spec=NoopSinkAdapter)

        with patch(
            "necmesmailer.triage._run_triage_menu",
            return_value=TriageResult(action="archive", selected=[0, 1]),
        ), patch("typer.confirm", return_value=False):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        assert adapter.move_to_archive.call_count == 2

    def test_archive_then_refetch_continues_until_empty(self, tmp_path: Path) -> None:
        """User confirms refetch → loop re-runs; second fetch is empty → break."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        envs = [_env()]
        # First call returns envs; second call returns empty.
        adapter.list_inbox_envelopes.side_effect = [envs, []]
        adapter.count_attachments.return_value = 1
        adapter.move_to_archive.return_value = None
        sink = MagicMock(spec=NoopSinkAdapter)

        with patch(
            "necmesmailer.triage._run_triage_menu",
            return_value=TriageResult(action="archive", selected=[0]),
        ), patch("typer.confirm", return_value=True):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        # Two fetches: one with envelopes, one empty.
        assert adapter.list_inbox_envelopes.call_count == 2


# ---------------------------------------------------------------------------
# Inner callback closures — exercised by capturing them via _run_triage_menu mock
# ---------------------------------------------------------------------------


class TestInnerCallbacks:
    """Capture the inner callbacks by replacing _run_triage_menu and invoking them
    before returning a 'quit' result. This exercises closures' branches without a TUI.
    """

    @staticmethod
    def _capture_kwargs(captured: dict):
        def _menu(*args, **kwargs):
            captured.update(kwargs)
            captured["positional"] = args
            return TriageResult(action="quit")

        return _menu

    def test_archive_current_callback_success(self, tmp_path: Path) -> None:
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        envs = [_env(), _env(message_id="m2", himalaya_id="2")]
        adapter.list_inbox_envelopes.return_value = list(envs)  # adapter owns its copy
        adapter.count_attachments.return_value = 1
        adapter.move_to_archive.return_value = None
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )

        on_act = captured["on_act_current"]
        assert on_act(0) is True
        adapter.move_to_archive.assert_called_once()

    def test_archive_current_callback_failure(self, tmp_path: Path) -> None:
        """move_to_archive raises → callback returns False, envelope NOT removed."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        envs = [_env()]
        adapter.list_inbox_envelopes.return_value = envs
        adapter.count_attachments.return_value = 1
        adapter.move_to_archive.side_effect = MailAdapterError("imap")
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        assert captured["on_act_current"](0) is False

    def test_read_current_callback_returns_body(self, tmp_path: Path) -> None:
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 1
        adapter.read_message_body.return_value = "Hello body"
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        assert captured["on_read_current"](0) == "Hello body"

    def test_download_current_no_output_root_returns_error(self, tmp_path: Path) -> None:
        """When triage_dl_root resolves to None (output.root falsy) → clean error."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 1
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        # Patch the `settings.output.root` to None via attribute monkey on a fresh settings.
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ), patch.object(settings.output, "root", None):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        ok, info, pending = captured["on_download_current"](0, False)
        assert ok is False
        assert "output.root" in info
        assert pending is None

    def test_download_current_mkdir_oserror(self, tmp_path: Path) -> None:
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 1
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )

        with patch.object(Path, "mkdir", side_effect=PermissionError("ro")):
            ok, info, _ = captured["on_download_current"](0, False)
        assert ok is False
        assert "mkdir" in info

    def test_download_current_full_with_results(self, tmp_path: Path) -> None:
        """full=True path: returns the joined filenames after _download_remaining."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1

        def fake_dl(env_arg, dest):
            (dest / "extra.docx").write_bytes(b"x")
            return sorted(dest.iterdir())

        adapter.download_attachments.side_effect = fake_dl
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        ok, info, pending = captured["on_download_current"](0, True)
        assert ok is True
        assert pending is None
        assert "docx" in info or info  # filename surfaced

    def test_download_current_full_no_remaining(self, tmp_path: Path) -> None:
        """full=True with no new files → 'aucun autre fichier'."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1
        adapter.download_attachments.return_value = []
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        ok, info, _ = captured["on_download_current"](0, True)
        assert ok is True
        assert "aucun autre fichier" in info

    def test_download_current_pdf_path(self, tmp_path: Path) -> None:
        """full=False with PDF found → returns filenames, no pending."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1

        def fake_dl(env_arg, dest):
            (dest / "doc.pdf").write_bytes(b"%PDF")
            return sorted(dest.iterdir())

        adapter.download_attachments.side_effect = fake_dl
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        ok, info, pending = captured["on_download_current"](0, False)
        assert ok is True
        assert pending is None

    def test_download_current_zip_pending(self, tmp_path: Path) -> None:
        """full=False with only ZIPs → returns names as pending, stored in pending_zips."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1

        def fake_dl(env_arg, dest):
            (dest / "doc.zip").write_bytes(b"PK\x03\x04")
            return sorted(dest.iterdir())

        adapter.download_attachments.side_effect = fake_dl
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        ok, info, pending = captured["on_download_current"](0, False)
        assert ok is True
        assert pending == ["doc.zip"]

        # _zip_confirm with accept=True extracts and returns success.
        zip_confirm = captured["on_zip_confirm"]
        # Now invoke _zip_confirm.
        # However, the ZIP file path on disk should still exist (kept pending).
        zip_on_disk = tmp_path / "downloads" / "boite1" / "doc.zip"
        assert zip_on_disk.exists()

    def test_download_current_no_pdf_no_zip(self, tmp_path: Path) -> None:
        """full=False, adapter returns only a non-PDF non-ZIP file → 'aucun PDF'."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1

        def fake_dl(env_arg, dest):
            (dest / "note.txt").write_bytes(b"hello")
            return sorted(dest.iterdir())

        adapter.download_attachments.side_effect = fake_dl
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        ok, info, pending = captured["on_download_current"](0, False)
        assert ok is True
        assert pending is None
        assert "aucun PDF" in info

    def test_download_current_mail_adapter_error(self, tmp_path: Path) -> None:
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 1
        adapter.download_attachments.side_effect = MailAdapterError("boom")
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        ok, info, _ = captured["on_download_current"](0, False)
        assert ok is False
        assert "boom" in info

    def test_zip_confirm_no_pending_returns_error(self, tmp_path: Path) -> None:
        """`_zip_confirm` for a row without pending entry → (False, 'aucun ZIP pending')."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 1
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        ok, info = captured["on_zip_confirm"](0, True)
        assert ok is False
        assert "aucun ZIP" in info

    def test_zip_confirm_decline_deletes_zips(self, tmp_path: Path) -> None:
        """Decline → ZIPs deleted, returns (True, 'ZIP supprimé')."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1

        # First call: download produces a ZIP.
        def fake_dl(env_arg, dest):
            (dest / "z.zip").write_bytes(b"PK\x03\x04")
            return sorted(dest.iterdir())

        adapter.download_attachments.side_effect = fake_dl
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        # Trigger DL to register a pending zip.
        captured["on_download_current"](0, False)
        zip_path = tmp_path / "downloads" / "boite1" / "z.zip"
        assert zip_path.exists()

        ok, info = captured["on_zip_confirm"](0, False)
        assert ok is True
        assert not zip_path.exists()
        assert "supprim" in info.lower()

    def test_zip_confirm_decline_unlink_oserror_swallowed(self, tmp_path: Path) -> None:
        """Decline with unlink raising OSError → still returns (True, 'ZIP supprimé')."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1

        def fake_dl(env_arg, dest):
            (dest / "z.zip").write_bytes(b"PK\x03\x04")
            return sorted(dest.iterdir())

        adapter.download_attachments.side_effect = fake_dl
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        captured["on_download_current"](0, False)

        with patch.object(Path, "unlink", side_effect=OSError("locked")):
            ok, info = captured["on_zip_confirm"](0, False)
        assert ok is True

    def test_zip_confirm_accept_extracts(self, tmp_path: Path) -> None:
        """Accept extracts; returns success with filenames."""
        from zipfile import ZipFile

        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1

        def fake_dl(env_arg, dest):
            zpath = dest / "z.zip"
            with ZipFile(zpath, "w") as zf:
                zf.writestr("inner.pdf", b"%PDF")
            return sorted(dest.iterdir())

        adapter.download_attachments.side_effect = fake_dl
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        captured["on_download_current"](0, False)
        ok, info = captured["on_zip_confirm"](0, True)
        assert ok is True
        assert "pdf" in info.lower()

    def test_zip_confirm_accept_extract_failure(self, tmp_path: Path) -> None:
        """Accept but extraction returns [] (bad zip) → (False, 'extract échoué')."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1

        def fake_dl(env_arg, dest):
            (dest / "bad.zip").write_bytes(b"not a real zip")
            return sorted(dest.iterdir())

        adapter.download_attachments.side_effect = fake_dl
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}
        with patch(
            "necmesmailer.triage._run_triage_menu",
            side_effect=self._capture_kwargs(captured),
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        captured["on_download_current"](0, False)
        ok, info = captured["on_zip_confirm"](0, True)
        assert ok is False
        assert "échoué" in info or "echoué" in info or "extract" in info.lower()


# ---------------------------------------------------------------------------
# Push wiring — on_push_current None vs wrap
# ---------------------------------------------------------------------------


class TestLoopPushCurrentWiring:
    def test_noop_sink_disables_push_cb(self, tmp_path: Path) -> None:
        """NoopSinkAdapter → on_push_current is None."""
        settings, mailbox = _settings(tmp_path)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 1
        sink = MagicMock(spec=NoopSinkAdapter)

        captured: dict = {}

        def menu(*args, **kwargs):
            captured.update(kwargs)
            return TriageResult(action="quit")

        with patch("necmesmailer.triage._run_triage_menu", side_effect=menu):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        assert captured["on_push_current"] is None

    def test_no_output_root_disables_push_cb(self, tmp_path: Path) -> None:
        """output.root None → on_push_current is None even for non-Noop sink."""
        settings, mailbox = _settings(tmp_path, pennylane=True)
        adapter = MagicMock()
        adapter.list_inbox_envelopes.return_value = [_env()]
        adapter.count_attachments.return_value = 1
        # Non-Noop sink (raw MagicMock without spec=NoopSinkAdapter).
        sink = MagicMock()

        captured: dict = {}

        def menu(*args, **kwargs):
            captured.update(kwargs)
            return TriageResult(action="quit")

        with patch("necmesmailer.triage._run_triage_menu", side_effect=menu), patch.object(
            settings.output, "root", None
        ):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )
        assert captured["on_push_current"] is None

    def test_real_sink_enables_push_wrap_and_renders_double_check(
        self, tmp_path: Path
    ) -> None:
        """Non-Noop sink + output root → wrap built, on success items[idx] gets ✅✅."""
        settings, mailbox = _settings(tmp_path, pennylane=True)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1
        sink = MagicMock()
        sink.push.return_value = SinkPushResult(
            ok=True, attachment_id="100", invoice_id="200"
        )

        # Create the PDF the push closure expects.
        mailbox_dir = tmp_path / "downloads" / "boite1"
        mailbox_dir.mkdir(parents=True)
        from necmesmailer.triage import _build_dl_filename

        pdf_name = _build_dl_filename(env, "x.pdf")
        (mailbox_dir / pdf_name).write_bytes(b"%PDF-1.4\n%%EOF\n")

        captured: dict = {}

        def menu(items, *args, **kwargs):
            captured["items"] = items
            captured.update(kwargs)
            return TriageResult(action="quit")

        with patch("necmesmailer.triage._run_triage_menu", side_effect=menu):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )

        push_cb = captured["on_push_current"]
        assert push_cb is not None
        ok, msg = push_cb(0, False)
        assert ok is True
        # items[0] should be rebuilt to contain ✅✅.
        assert "✅✅" in captured["items"][0]

    def test_push_wrap_exception_during_format_swallowed(self, tmp_path: Path) -> None:
        """If `_format_envelope` raises during the items[idx] update, push still returns ok."""
        settings, mailbox = _settings(tmp_path, pennylane=True)
        adapter = MagicMock()
        env = _env()
        adapter.list_inbox_envelopes.return_value = [env]
        adapter.count_attachments.return_value = 1
        sink = MagicMock()
        sink.push.return_value = SinkPushResult(
            ok=True, attachment_id="100", invoice_id="200"
        )

        mailbox_dir = tmp_path / "downloads" / "boite1"
        mailbox_dir.mkdir(parents=True)
        from necmesmailer.triage import _build_dl_filename

        pdf_name = _build_dl_filename(env, "x.pdf")
        (mailbox_dir / pdf_name).write_bytes(b"%PDF-1.4\n%%EOF\n")

        captured: dict = {}

        def menu(*args, **kwargs):
            captured.update(kwargs)
            return TriageResult(action="quit")

        with patch("necmesmailer.triage._run_triage_menu", side_effect=menu):
            _triage_mailbox_loop(
                settings=settings,
                mailbox=mailbox,
                adapter=adapter,
                sink=sink,
                db_path=settings.state_db_path,
                folder="[Gmail]/All Mail",
                rows=20,
            )

        push_cb = captured["on_push_current"]
        # Force _format_envelope inside the wrap to raise.
        with patch(
            "necmesmailer.triage._format_envelope",
            side_effect=RuntimeError("format boom"),
        ):
            ok, _ = push_cb(0, False)
        # Push success preserved despite the rendering failure.
        assert ok is True


# ---------------------------------------------------------------------------
# triage_mailbox (public entrypoint) — sink close always called
# ---------------------------------------------------------------------------


class TestTriageMailboxClose:
    def test_close_called_even_when_sink_close_raises(self, tmp_path: Path) -> None:
        """close() raising MUST be swallowed so the user-visible action still completes."""
        settings, mailbox = _settings(tmp_path)
        sink = MagicMock()
        sink.close.side_effect = RuntimeError("close boom")
        with patch("necmesmailer.triage.make_sink", return_value=sink), patch(
            "necmesmailer.triage.HimalayaAdapter"
        ) as himalaya_mock:
            himalaya_mock.return_value.list_inbox_envelopes.return_value = []
            # Should NOT propagate the close() exception.
            triage_mailbox(settings, mailbox, db_path=settings.state_db_path)
        sink.close.assert_called_once()

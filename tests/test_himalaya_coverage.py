"""Coverage tests for HimalayaAdapter — JSON parsing edge cases and read/count helpers.

Hits the un-covered branches in src/necmesmailer/mail/himalaya.py:
- list_inbox_envelopes — non-list JSON / malformed envelopes
- read_message_body — error paths (MailAdapterError swallowed, JSONDecodeError, non-string body)
- count_attachments — None body short-circuit + part marker counting
- _parse_envelope — KeyError/ValueError path skipping malformed entries
- _extract_message_id — fallback synthesizing imap-uid form
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from necmesmailer.config import MailboxConfig, NecmesmailerSettings
from necmesmailer.mail import MailAdapterError
from necmesmailer.mail.himalaya import HimalayaAdapter
from necmesmailer.mail.types import EmailEnvelope


def _settings(tmp_path: Path) -> NecmesmailerSettings:
    return NecmesmailerSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@b.com")],
        himalaya_config_path=tmp_path / "himalaya.toml",
        state_db_path=tmp_path / "state.db",
    )


def _ok(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=stderr)


def _env(himalaya_id: str = "1") -> EmailEnvelope:
    return EmailEnvelope(
        message_id=f"<msg-{himalaya_id}@x>",
        himalaya_id=himalaya_id,
        mailbox_name="boite1",
        subject="Subject",
        sender_email="snd@x.com",
        received_at=datetime.now(tz=timezone.utc),
    )


# ---------------------------------------------------------------------------
# list_inbox_envelopes — JSON edge cases
# ---------------------------------------------------------------------------


class TestListInboxEnvelopesJsonErrors:
    def test_invalid_json_raises_mail_adapter_error(self, tmp_path: Path) -> None:
        """Stdout that is not valid JSON → MailAdapterError mentioning the mailbox."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout="not-json"),
        ):
            with pytest.raises(MailAdapterError) as ei:
                adapter.list_inbox_envelopes(MailboxConfig(name="boite1", email="a@b.com"))
        assert "parse" in str(ei.value).lower() or "json" in str(ei.value).lower()

    def test_json_not_array_raises_mail_adapter_error(self, tmp_path: Path) -> None:
        """JSON object instead of array → MailAdapterError 'did not return a JSON array'."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps({"id": "1"})),
        ):
            with pytest.raises(MailAdapterError) as ei:
                adapter.list_inbox_envelopes(MailboxConfig(name="boite1", email="a@b.com"))
        assert "array" in str(ei.value).lower() or "json" in str(ei.value).lower()

    def test_malformed_envelope_entries_are_skipped(self, tmp_path: Path) -> None:
        """An envelope dict missing 'id' is skipped — others still parsed."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        # Two entries: one valid, one missing the required 'id' key.
        payload = [
            {
                "id": "42",
                "subject": "Hello",
                "from": {"addr": "a@b.com", "name": "Alice"},
                "date": "2026-05-15T09:30:00Z",
                "message_id": "msg-42@x",
            },
            {
                # No 'id' key → triggers KeyError in _parse_envelope → returns None.
                "subject": "Bad",
                "from": {"addr": "x@y.com"},
                "date": "2026-05-15T10:00:00Z",
            },
        ]
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps(payload)),
        ):
            envs = adapter.list_inbox_envelopes(
                MailboxConfig(name="boite1", email="a@b.com")
            )
        assert len(envs) == 1
        assert envs[0].himalaya_id == "42"

    def test_envelope_without_message_id_uses_synth_fallback(self, tmp_path: Path) -> None:
        """No `message_id` key → synthesized 'imap-uid-<id>@<mailbox>' identifier."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        payload = [
            {
                "id": "7",
                "subject": "S",
                "from": {"addr": "a@b.com"},
                "date": "2026-05-15T09:30:00Z",
                # No message_id key at all.
            }
        ]
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps(payload)),
        ):
            envs = adapter.list_inbox_envelopes(
                MailboxConfig(name="boite1", email="a@b.com")
            )
        assert len(envs) == 1
        assert envs[0].message_id == "imap-uid-7@boite1"

    def test_envelope_with_empty_message_id_uses_synth_fallback(
        self, tmp_path: Path
    ) -> None:
        """Empty message_id string → falls back to synth form (truthiness gate)."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        payload = [
            {
                "id": "9",
                "subject": "S",
                "from": {"addr": "a@b.com"},
                "date": "2026-05-15T09:30:00Z",
                "message_id": "",  # Empty → falsy → fallback.
            }
        ]
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps(payload)),
        ):
            envs = adapter.list_inbox_envelopes(
                MailboxConfig(name="boite1", email="a@b.com")
            )
        assert envs[0].message_id == "imap-uid-9@boite1"

    def test_envelope_with_no_date_uses_now(self, tmp_path: Path) -> None:
        """Missing date string → defaults to datetime.now(tz=utc)."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        payload = [
            {
                "id": "3",
                "subject": "S",
                "from": {"addr": "a@b.com"},
                "message_id": "m3@x",
                # No date.
            }
        ]
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps(payload)),
        ):
            envs = adapter.list_inbox_envelopes(
                MailboxConfig(name="boite1", email="a@b.com")
            )
        assert envs[0].received_at is not None


# ---------------------------------------------------------------------------
# read_message_body — error paths
# ---------------------------------------------------------------------------


class TestReadMessageBody:
    def test_success_returns_decoded_body(self, tmp_path: Path) -> None:
        """JSON-encoded body string → returned verbatim."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps("Hello body <#part type=...>")),
        ):
            body = adapter.read_message_body(_env())
        assert body == "Hello body <#part type=...>"

    def test_mail_adapter_error_returns_none(self, tmp_path: Path) -> None:
        """If himalaya CLI returns non-zero → MailAdapterError swallowed → None."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="not found"
            ),
        ):
            assert adapter.read_message_body(_env()) is None

    def test_invalid_json_returns_none(self, tmp_path: Path) -> None:
        """Non-JSON stdout → JSONDecodeError swallowed → None."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout="not-json"),
        ):
            assert adapter.read_message_body(_env()) is None

    def test_non_string_body_returns_none(self, tmp_path: Path) -> None:
        """JSON that decodes to a non-string (e.g. dict) → returns None."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps({"unexpected": "shape"})),
        ):
            assert adapter.read_message_body(_env()) is None


# ---------------------------------------------------------------------------
# count_attachments — body parsing
# ---------------------------------------------------------------------------


class TestCountAttachments:
    def test_none_body_returns_zero(self, tmp_path: Path) -> None:
        """When read_message_body returns None → count is 0 (no exception)."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr="boom"
            ),
        ):
            assert adapter.count_attachments(_env()) == 0

    def test_empty_body_returns_zero(self, tmp_path: Path) -> None:
        """Empty string body → 0 (truthiness short-circuit)."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps("")),
        ):
            assert adapter.count_attachments(_env()) == 0

    def test_counts_part_markers(self, tmp_path: Path) -> None:
        """Counts `<#part ` occurrences in the body."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        body = (
            "Header lines\n"
            "<#part type=application/pdf filename=a.pdf>\n"
            "<#part type=image/png filename=b.png>\n"
            "<#part type=text/plain>\n"
            "Some text"
        )
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps(body)),
        ):
            assert adapter.count_attachments(_env()) == 3

    def test_no_part_markers_returns_zero(self, tmp_path: Path) -> None:
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(stdout=json.dumps("Plain body, no markers.")),
        ):
            assert adapter.count_attachments(_env()) == 0


# ---------------------------------------------------------------------------
# _run — FileNotFoundError path
# ---------------------------------------------------------------------------


class TestRunFileNotFound:
    def test_file_not_found_raises_mail_adapter_error(self, tmp_path: Path) -> None:
        adapter = HimalayaAdapter(_settings(tmp_path))
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            side_effect=FileNotFoundError("no himalaya"),
        ):
            with pytest.raises(MailAdapterError) as ei:
                adapter.health_check(MailboxConfig(name="boite1", email="a@b.com"))
        assert "himalaya" in str(ei.value).lower()


# ---------------------------------------------------------------------------
# download_attachments
# ---------------------------------------------------------------------------


class TestDownloadAttachments:
    def test_creates_dest_dir_and_returns_sorted_files(self, tmp_path: Path) -> None:
        """`download_attachments` mkdirs the dest, calls himalaya, returns sorted dir contents."""
        adapter = HimalayaAdapter(_settings(tmp_path))
        env = _env(himalaya_id="55")
        dest = tmp_path / "drop"  # not yet created — adapter must mkdir.

        def fake_run(*args, **kwargs):
            # Simulate himalaya writing two files to the dest dir.
            (dest / "b.pdf").write_bytes(b"%PDF-1.4")
            (dest / "a.pdf").write_bytes(b"%PDF-1.4")
            return _ok()

        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            side_effect=fake_run,
        ):
            files = adapter.download_attachments(env, dest)
        assert dest.is_dir()
        # sorted -> a.pdf before b.pdf
        assert [p.name for p in files] == ["a.pdf", "b.pdf"]

    def test_invokes_himalaya_with_correct_argv(self, tmp_path: Path) -> None:
        adapter = HimalayaAdapter(_settings(tmp_path))
        env = _env(himalaya_id="7")
        dest = tmp_path / "dl"
        dest.mkdir()
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=_ok(),
        ) as m:
            adapter.download_attachments(env, dest)
        argv = m.call_args.args[0]
        assert "attachment" in argv
        assert "download" in argv
        assert "7" in argv
        # destination flag
        assert "--downloads-dir" in argv

    def test_subprocess_error_raises_mail_adapter_error(self, tmp_path: Path) -> None:
        adapter = HimalayaAdapter(_settings(tmp_path))
        env = _env(himalaya_id="9")
        dest = tmp_path / "dl"
        dest.mkdir()
        with patch(
            "necmesmailer.mail.himalaya.subprocess.run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=2, stdout="", stderr="imap failed"
            ),
        ):
            with pytest.raises(MailAdapterError):
                adapter.download_attachments(env, dest)

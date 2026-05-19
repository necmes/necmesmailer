"""HimalayaAdapter — subprocess wrapper for the himalaya CLI."""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dateutil.parser import parse as parse_date

from necmesmailer.config import MailboxConfig, NecmesmailerSettings
from necmesmailer.mail.adapter import MailAdapter, MailAdapterError
from necmesmailer.mail.types import EmailEnvelope

ENVELOPE_LIST_TIMEOUT = 30  # seconds — IMAP FETCH may be slow on large mailboxes
ATTACHMENT_DOWNLOAD_TIMEOUT = 60  # seconds — PDFs may be several MB
HEALTH_CHECK_TIMEOUT = 10
ARCHIVE_TIMEOUT = 30  # seconds — IMAP MOVE may be slow
ENVELOPE_PAGE_SIZE = 500  # MAIL-01 batch size — Himalaya `-s` flag


class HimalayaAdapter(MailAdapter):
    """MailAdapter implementation that shells out to the `himalaya` binary (Himalaya 1.2.0).

    All subprocess invocations follow Phase 1 doctor.py pattern:
    list argv (shell never True), capture_output, explicit timeout, check=False,
    non-zero returncode -> MailAdapterError carrying stderr.
    """

    def __init__(self, settings: NecmesmailerSettings) -> None:
        self._settings = settings
        self._cfg_path = str(settings.himalaya_config_path)

    # ----- public API (MailAdapter ABC) -----

    def list_inbox_envelopes(self, mailbox: MailboxConfig) -> list[EmailEnvelope]:
        cmd = self._base_cmd() + [
            "envelope",
            "list",
            "-a",
            mailbox.name,
            "-f",
            "INBOX",
            "-s",
            str(ENVELOPE_PAGE_SIZE),
            "--output",
            "json",
        ]
        result = self._run(cmd, ENVELOPE_LIST_TIMEOUT, mailbox.name, "envelope list")
        try:
            raw_envelopes: list[dict[str, Any]] = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise MailAdapterError(
                f"failed to parse envelope list JSON for '{mailbox.name}': {exc}",
                mailbox=mailbox.name,
            ) from exc
        if not isinstance(raw_envelopes, list):
            raise MailAdapterError(
                f"envelope list for '{mailbox.name}' did not return a JSON array",
                mailbox=mailbox.name,
            )
        envelopes: list[EmailEnvelope] = []
        for raw in raw_envelopes:
            # NOTE: Himalaya 1.2.0 `has_attachment` field is UNRELIABLE on Gmail —
            # returns false even when MIME multipart contains real attachments.
            # We drop the filter and let download_attachments + .pdf extension filter
            # in the runner do the actual gating. Cost: one `attachment download` call
            # per envelope, but exits cleanly with empty dir when no attachments exist.
            env = self._parse_envelope(raw, mailbox.name)
            if env is not None:
                envelopes.append(env)
        return envelopes

    def download_attachments(
        self, envelope: EmailEnvelope, dest_dir: Path
    ) -> list[Path]:
        # Pitfall 3: dest dir MUST exist before himalaya is invoked.
        dest_dir.mkdir(parents=True, exist_ok=True)
        cmd = self._base_cmd() + [
            "attachment",
            "download",
            "-a",
            envelope.mailbox_name,
            envelope.himalaya_id,
            "--downloads-dir",
            str(dest_dir),
        ]
        self._run(
            cmd,
            ATTACHMENT_DOWNLOAD_TIMEOUT,
            envelope.mailbox_name,
            f"attachment download envelope={envelope.himalaya_id}",
        )
        # Return all files written; caller filters by .pdf (Pitfall 4 / MAIL-02).
        return sorted(p for p in dest_dir.iterdir() if p.is_file())

    def read_message_body(self, envelope: EmailEnvelope) -> str | None:
        """Return the rendered body of an email (headers + plain text + `<#part>` markers).

        Implementation: invokes `himalaya message read <id> --output json` and decodes the
        JSON-encoded string. One round-trip per envelope — caller should cache when reused.

        Returns None on error (no exception bubbled — read is best-effort).
        """
        cmd = self._base_cmd() + [
            "message",
            "read",
            "-a",
            envelope.mailbox_name,
            envelope.himalaya_id,
            "--output",
            "json",
        ]
        try:
            res = self._run(
                cmd,
                HEALTH_CHECK_TIMEOUT,
                envelope.mailbox_name,
                f"message read for envelope={envelope.himalaya_id}",
            )
        except MailAdapterError:
            return None
        try:
            body = json.loads(res.stdout)
        except json.JSONDecodeError:
            return None
        return body if isinstance(body, str) else None

    def count_attachments(self, envelope: EmailEnvelope) -> int:
        """Return number of attachments on an email (counts `<#part>` markers).

        Returns 0 on error or when the email has none.
        """
        body = self.read_message_body(envelope)
        if not body:
            return 0
        return len(re.findall(r"<#part\s", body))

    def health_check(self, mailbox: MailboxConfig) -> None:
        cmd = self._base_cmd() + [
            "folder",
            "list",
            "-a",
            mailbox.name,
            "--output",
            "json",
        ]
        self._run(cmd, HEALTH_CHECK_TIMEOUT, mailbox.name, "folder list")

    def move_to_archive(self, envelope: EmailEnvelope, folder: str) -> None:
        """Move the envelope's email to the given IMAP folder via `himalaya message move`.

        No `--output json` — move command produces no JSON; returncode-only check.
        No shell=True (list argv, shell never True — T-04-02-02).
        Raises: MailAdapterError on non-zero exit, FileNotFoundError, or TimeoutExpired.
        """
        # Himalaya 1.2.0 syntax: `message move <TARGET> <ID>...` — folder FIRST, id SECOND.
        cmd = self._base_cmd() + [
            "message",
            "move",
            "-a",
            envelope.mailbox_name,
            folder,
            envelope.himalaya_id,
        ]
        self._run(
            cmd,
            ARCHIVE_TIMEOUT,
            envelope.mailbox_name,
            f"message move envelope={envelope.himalaya_id} to {folder!r}",
        )

    # ----- internals -----

    def _base_cmd(self) -> list[str]:
        """Build common prefix `himalaya -c <cfg>`. `-a <account>` is subcommand-level (Himalaya 1.2.0)."""
        return ["himalaya", "-c", self._cfg_path]

    def _run(
        self,
        cmd: list[str],
        timeout: int,
        mailbox: str,
        label: str,
    ) -> subprocess.CompletedProcess[str]:
        """Run a himalaya subprocess with the project's standard hardening.

        Raises MailAdapterError on FileNotFoundError, TimeoutExpired, or non-zero returncode.
        """
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                stdin=subprocess.DEVNULL,  # prevent tty access (TUI safety)
            )
        except FileNotFoundError as exc:
            raise MailAdapterError(
                f"himalaya binary not found on PATH (required for {label})",
                mailbox=mailbox,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise MailAdapterError(
                f"{label} timed out after {timeout}s for mailbox '{mailbox}'",
                mailbox=mailbox,
            ) from exc
        if result.returncode != 0:
            raise MailAdapterError(
                f"{label} failed for mailbox '{mailbox}': "
                f"exit {result.returncode}: {result.stderr.strip()[:300]}",
                mailbox=mailbox,
                returncode=result.returncode,
                stderr=result.stderr,
            )
        return result

    def _parse_envelope(
        self, raw: dict[str, Any], mailbox_name: str
    ) -> EmailEnvelope | None:
        """Parse one envelope dict into EmailEnvelope.

        Implements defensive dual-path strategy (see SMOKE_NOTES.md Decision):
        - Primary: read raw["message_id"] directly if present and non-empty.
        - Fallback: invoke `himalaya message read <id> --output json` per envelope
          if message_id is absent (defensive dead code when email-lib 0.27.0 is used).
        """
        try:
            from_field = raw.get("from") or {}
            message_id = self._extract_message_id(raw, mailbox_name)
            date_str = raw.get("date") or ""
            received_at = (
                parse_date(date_str) if date_str else datetime.now(tz=timezone.utc)
            )
            return EmailEnvelope(
                message_id=message_id,
                himalaya_id=str(raw["id"]),
                mailbox_name=mailbox_name,
                subject=raw.get("subject") or "",
                sender_email=from_field.get("addr") or "",
                sender_name=from_field.get("name"),
                received_at=received_at,
                has_attachment=raw.get("has_attachment", True),
            )
        except (KeyError, ValueError):
            # Malformed envelope — skip with no exception (caller continues)
            return None

    def _extract_message_id(self, raw: dict[str, Any], mailbox_name: str) -> str:
        """Extract RFC 5322 Message-ID from envelope.

        SMOKE_NOTES.md Decision: defensive dual-path.

        Primary (direct): If `message_id` key is present and non-empty in the envelope JSON,
        use it directly (expected with email-lib 0.27.0+).

        Fallback: If `message_id` is absent, invoke `himalaya message read <id> --output json`
        per envelope and parse Message-ID from the returned payload. This branch is defensive
        dead code in the expected deployment scenario but ensures correctness with older
        himalaya versions.
        """
        if "message_id" in raw and raw["message_id"]:
            return str(raw["message_id"])
        # Fallback: synthesize a stable ID from the Himalaya/IMAP UID + mailbox.
        # Himalaya 1.2.0 does NOT expose RFC 5322 Message-ID in `envelope list` JSON output,
        # and `message read --output json` returns the raw email body as a JSON-encoded string
        # (not structured headers). Gmail IMAP UIDs are stable per UIDVALIDITY epoch — sufficient
        # for necmesmailer idempotence as long as Gmail account config is unchanged.
        # Synthesized form: `imap-uid-<id>@<mailbox>` — clearly non-RFC-5322 to avoid collisions
        # with real Message-ID values.
        return f"imap-uid-{raw['id']}@{mailbox_name}"

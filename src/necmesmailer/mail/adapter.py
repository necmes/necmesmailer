"""Abstract MailAdapter interface — concrete impl is HimalayaAdapter (himalaya.py)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from necmesmailer.config import MailboxConfig
from necmesmailer.mail.types import EmailEnvelope


class MailAdapterError(Exception):
    """Raised when a MailAdapter operation fails (subprocess error, parse error, etc.)."""

    def __init__(
        self,
        message: str,
        *,
        mailbox: str | None = None,
        returncode: int | None = None,
        stderr: str | None = None,
    ) -> None:
        super().__init__(message)
        self.mailbox = mailbox
        self.returncode = returncode
        self.stderr = stderr


class MailAdapter(ABC):
    """Adapter ABC for listing emails and downloading attachments.

    All concrete implementations MUST honour MAIL-05 (config isolation via --config flag)
    and MUST raise MailAdapterError on subprocess or parse failures.
    """

    @abstractmethod
    def list_inbox_envelopes(self, mailbox: MailboxConfig) -> list[EmailEnvelope]:
        """Return INBOX envelopes with has_attachment=True for the given mailbox.

        Order: reverse-chronological (newest first), as returned by Himalaya.
        Raises: MailAdapterError on subprocess or JSON parse failure.
        """
        ...

    @abstractmethod
    def download_attachments(
        self, envelope: EmailEnvelope, dest_dir: Path
    ) -> list[Path]:
        """Download ALL attachments for the envelope to dest_dir.

        Caller must filter the returned paths to .pdf afterwards (MAIL-02 / Pitfall 4).
        dest_dir must NOT exist or MUST be writable; implementation creates it with
        mkdir(parents=True, exist_ok=True) before invoking himalaya (Pitfall 3).
        Returns: list of downloaded file paths (may include non-PDF attachments).
        Raises: MailAdapterError on subprocess failure.
        """
        ...

    @abstractmethod
    def health_check(self, mailbox: MailboxConfig) -> None:
        """Verify adapter can reach the mailbox (lightweight probe).

        Raises: MailAdapterError if the mailbox is unreachable.
        """
        ...

    @abstractmethod
    def move_to_archive(self, envelope: EmailEnvelope, folder: str) -> None:
        """Move the envelope's email to the given IMAP folder.

        For Gmail, `folder` is locale-dependent (e.g. '[Gmail]/All Mail',
        '[Gmail]/Tous les messages'). The caller (runner) pulls this from
        MailboxConfig.gmail_archive_folder.

        Raises: MailAdapterError on subprocess/IMAP failure.
        """
        ...

"""Unit tests for necmesmailer.mail.types — Pydantic models EmailEnvelope and AttachmentInfo."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from pydantic import ValidationError

from necmesmailer.mail.adapter import MailAdapter, MailAdapterError
from necmesmailer.mail.types import AttachmentInfo, EmailEnvelope

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NOW = datetime.now(tz=timezone.utc)


def _make_envelope(**overrides: object) -> EmailEnvelope:
    """Build a minimal valid EmailEnvelope, overriding fields as needed."""
    defaults: dict[str, object] = dict(
        message_id="abc@mail.gmail.com",
        himalaya_id="42",
        mailbox_name="boite1",
        subject="Test subject",
        sender_email="sender@example.com",
        received_at=_NOW,
    )
    defaults.update(overrides)
    return EmailEnvelope(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# EmailEnvelope tests
# ---------------------------------------------------------------------------


def test_email_envelope_strips_angle_brackets_from_message_id() -> None:
    env = EmailEnvelope(
        message_id="<abc@mail.gmail.com>",
        himalaya_id="42",
        mailbox_name="boite1",
        subject="hi",
        sender_email="x@y.com",
        received_at=_NOW,
    )
    assert env.message_id == "abc@mail.gmail.com"


def test_email_envelope_handles_message_id_without_brackets() -> None:
    env = _make_envelope(message_id="abc@mail.gmail.com")
    assert env.message_id == "abc@mail.gmail.com"


def test_email_envelope_requires_message_id() -> None:
    with pytest.raises(ValidationError):
        EmailEnvelope(  # type: ignore[call-arg]
            himalaya_id="42",
            mailbox_name="boite1",
            subject="hi",
            sender_email="x@y.com",
            received_at=_NOW,
        )


def test_email_envelope_requires_himalaya_id() -> None:
    with pytest.raises(ValidationError):
        EmailEnvelope(  # type: ignore[call-arg]
            message_id="abc@y.com",
            mailbox_name="boite1",
            subject="hi",
            sender_email="x@y.com",
            received_at=_NOW,
        )


def test_email_envelope_requires_mailbox_name() -> None:
    with pytest.raises(ValidationError):
        EmailEnvelope(  # type: ignore[call-arg]
            message_id="abc@y.com",
            himalaya_id="42",
            subject="hi",
            sender_email="x@y.com",
            received_at=_NOW,
        )


def test_email_envelope_requires_subject() -> None:
    with pytest.raises(ValidationError):
        EmailEnvelope(  # type: ignore[call-arg]
            message_id="abc@y.com",
            himalaya_id="42",
            mailbox_name="boite1",
            sender_email="x@y.com",
            received_at=_NOW,
        )


def test_email_envelope_requires_sender_email() -> None:
    with pytest.raises(ValidationError):
        EmailEnvelope(  # type: ignore[call-arg]
            message_id="abc@y.com",
            himalaya_id="42",
            mailbox_name="boite1",
            subject="hi",
            received_at=_NOW,
        )


def test_email_envelope_requires_received_at() -> None:
    with pytest.raises(ValidationError):
        EmailEnvelope(  # type: ignore[call-arg]
            message_id="abc@y.com",
            himalaya_id="42",
            mailbox_name="boite1",
            subject="hi",
            sender_email="x@y.com",
        )


def test_email_envelope_attachments_default_empty() -> None:
    env = _make_envelope()
    assert env.attachments == []


def test_email_envelope_sender_name_defaults_none() -> None:
    env = _make_envelope()
    assert env.sender_name is None


# ---------------------------------------------------------------------------
# AttachmentInfo tests
# ---------------------------------------------------------------------------


def test_attachment_info_constructs() -> None:
    att = AttachmentInfo(
        filename="invoice.pdf",
        local_path=Path("/tmp/invoice.pdf"),
        mime_type="application/pdf",
        size_bytes=1024,
        sha256="0" * 64,
    )
    assert att.filename == "invoice.pdf"
    assert att.local_path == Path("/tmp/invoice.pdf")
    assert isinstance(att.local_path, Path)
    assert att.mime_type == "application/pdf"
    assert att.size_bytes == 1024
    assert att.sha256 == "0" * 64


# ---------------------------------------------------------------------------
# MailAdapter ABC tests
# ---------------------------------------------------------------------------


def test_mail_adapter_is_abstract() -> None:
    with pytest.raises(TypeError):
        MailAdapter()  # type: ignore[abstract]


def test_mail_adapter_subclass_must_implement_three_methods() -> None:
    """Subclassing without implementing abstract methods raises TypeError on instantiation."""

    class IncompleteAdapter(MailAdapter):
        pass

    with pytest.raises(TypeError):
        IncompleteAdapter()  # type: ignore[abstract]


def test_mail_adapter_subclass_with_all_methods_instantiates() -> None:
    """A concrete subclass implementing all abstract methods can be instantiated."""
    from necmesmailer.config import MailboxConfig

    class ConcreteAdapter(MailAdapter):
        def list_inbox_envelopes(self, mailbox: MailboxConfig) -> list[EmailEnvelope]:
            return []

        def download_attachments(
            self, envelope: EmailEnvelope, dest_dir: Path
        ) -> list[Path]:
            return []

        def health_check(self, mailbox: MailboxConfig) -> None:
            pass

        def move_to_archive(self, envelope: EmailEnvelope, folder: str) -> None:
            pass

    adapter = ConcreteAdapter()
    assert isinstance(adapter, MailAdapter)


# ---------------------------------------------------------------------------
# MailAdapterError tests
# ---------------------------------------------------------------------------


def test_mail_adapter_error_carries_metadata() -> None:
    err = MailAdapterError(
        "something went wrong",
        mailbox="boite1",
        returncode=2,
        stderr="auth failed",
    )
    assert err.mailbox == "boite1"
    assert err.returncode == 2
    assert err.stderr == "auth failed"
    assert str(err) == "something went wrong"


def test_mail_adapter_error_defaults_none() -> None:
    err = MailAdapterError("minimal error")
    assert err.mailbox is None
    assert err.returncode is None
    assert err.stderr is None

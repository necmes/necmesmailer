"""sparkcli mail adapter package."""

from sparkcli.mail.adapter import MailAdapter, MailAdapterError
from sparkcli.mail.himalaya import HimalayaAdapter
from sparkcli.mail.types import AttachmentInfo, EmailEnvelope

__all__ = [
    "MailAdapter",
    "MailAdapterError",
    "HimalayaAdapter",
    "AttachmentInfo",
    "EmailEnvelope",
]

"""necmesmailer mail adapter package."""

from necmesmailer.mail.adapter import MailAdapter, MailAdapterError
from necmesmailer.mail.himalaya import HimalayaAdapter
from necmesmailer.mail.types import AttachmentInfo, EmailEnvelope

__all__ = [
    "MailAdapter",
    "MailAdapterError",
    "HimalayaAdapter",
    "AttachmentInfo",
    "EmailEnvelope",
]

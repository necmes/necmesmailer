"""necmesmailer sink — InvoiceSinkAdapter ABC + error hierarchy (SINK-01, SINK-02, SINK-04, SINK-07)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path

from necmesmailer.sink.types import SinkPushResult


class InvoiceSinkError(Exception):
    """Base error for all invoice-sink failures.

    Subclasses partition the error space by retry classification (transient vs
    terminal) and by user-facing French detail (status-bar messages in the TUI).

    Constructor stashes optional HTTP-context fields so the doctor + TUI can
    produce rich diagnostics without re-parsing the response body. Body snippet
    is truncated at construction to 500 chars to avoid pathological 5xx bodies
    (some Pennylane error pages can be megabytes — Pitfall 6).
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        body_snippet: str | None = None,
        pennylane_error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body_snippet = body_snippet[:500] if body_snippet is not None else None
        self.pennylane_error_code = pennylane_error_code


class SinkAuthError(InvoiceSinkError):
    """401 Unauthorized — token invalid or revoked. Terminal (D-16 — no retry)."""


class SinkPermissionError(InvoiceSinkError):
    """403 Forbidden — token valid but plan tier or scope insufficient.

    Caller (doctor + TUI) surfaces French detail mentioning "Essentiel" plan tier
    or the missing scope (e.g. ``e_invoices:all``). Terminal (D-16 — no retry).
    """


class SinkValidationError(InvoiceSinkError):
    """422 Unprocessable Entity — payload shape rejected. Terminal (D-16 — no retry).

    Pennylane's v2 supplier_invoices/import returns this when required fields are
    missing (verified Wave-0 spike 2026-05-17: error code ``NotExistRequiredKey``).
    """


class SinkRateLimitError(InvoiceSinkError):
    """429 Too Many Requests — retried internally with the response's ``retry-after``
    header; raised only after :data:`_RETRY_BACKOFFS` attempts are exhausted.
    """


class SinkTransportError(InvoiceSinkError):
    """Network unreachable, connection reset, or 5xx server error.

    Retried internally with exponential backoff (D-16); raised only after max
    retries are exhausted.
    """


class SinkConflictError(InvoiceSinkError):
    """422/409 with a duplicate marker — Pennylane refuses re-upload of the same
    PDF SHA-256. Terminal but semantically benign (the invoice is already there).
    """


class SinkSupplierNotFoundError(InvoiceSinkError):
    """Pennylane GET /suppliers returned zero matches for the company name.

    Phase 5 / Wave-0 spike finding (SPIKE-PAYLOAD-NOTES.md): the v2
    ``/supplier_invoices/import`` endpoint requires a server-side ``supplier_id``.
    necmesmailer does not extract this id via classification — we look it up by
    company name via ``GET /suppliers?name=<urlencoded>``. Zero matches → terminal
    user-facing error (the supplier must be created manually in the Pennylane UI
    before re-pressing ``p``). The TUI maps this to a French status-bar message:
    ``"✗ fournisseur introuvable: <name>"``.
    """


class InvoiceSinkAdapter(ABC):
    """Adapter ABC for pushing PDF invoices to an external accounting service.

    Bound to ONE mailbox at construction (D-14). Concrete impls MUST keep
    credentials in private attributes and MUST NOT include them in ``__repr__``
    (T-05-01-01).

    Concrete impls:
      - :class:`necmesmailer.sink.pennylane.PennylaneSinkAdapter` (Plan 05-02)
      - :class:`necmesmailer.sink.noop.NoopSinkAdapter`

    Future: TiimeSinkAdapter, IndySinkAdapter (deferred — see CONTEXT 'Deferred Ideas').
    """

    @abstractmethod
    def push(self, pdf_path: Path, *, message_id: str) -> SinkPushResult:
        """Push ``pdf_path`` to the sink.

        Returns a :class:`SinkPushResult` (never raises for normal failures —
        adapter MUST convert transport / 4xx / 5xx exceptions to
        ``SinkPushResult(ok=False, error=...)``).

        Raises:
            FileNotFoundError: ``pdf_path`` does not exist on disk.
            SinkValidationError: PDF exceeds the size limit (Pennylane refuses
                file_attachments > 100 MB — Pitfall 'file-upload bomb').
        """
        ...

    @abstractmethod
    def health_check(self) -> None:
        """Probe the sink for reachability + auth validity (D-22 uses ``GET /me``).

        Returns None on success.

        Raises:
            SinkAuthError: token invalid (401).
            SinkPermissionError: token valid but plan tier insufficient (403).
            SinkTransportError: network unreachable / 5xx.
            SinkValidationError: unexpected non-2xx that is not auth/permission/transport.
        """
        ...

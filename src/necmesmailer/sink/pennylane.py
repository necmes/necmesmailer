"""necmesmailer sink — PennylaneSinkAdapter (SINK-03, SINK-05, SINK-06, CFG-08).

HTTP client for the Pennylane Company API v2 supplier-invoice import flow (D-15).
Bound to ONE mailbox at construction (D-14). Token stays in a private attribute
and is NEVER included in ``__repr__``, ``__str__``, or any error message
(T-05-01-01, T-05-02-03). Retries on 5xx/429/connection per D-16
(1s/2s/4s/8s, max 4 attempts; honor ``retry-after`` up to a 30s cap).
4xx is terminal.

Phase 5 / Wave-0 spike (``SPIKE-PAYLOAD-NOTES.md``) empirically confirmed that
``POST /supplier_invoices/import`` REQUIRES the heavy 7-field payload
(``supplier_id``, ``date``, ``deadline``, ``currency_amount_before_tax``,
``currency_amount``, ``currency_tax``, ``invoice_lines``). There is no minimal
escape hatch. Since sparkCli's LLM does not currently extract ``supplier_id``
or amounts, this adapter:
  - resolves ``supplier_id`` via ``GET /suppliers?name=<urlencoded>`` (first match);
  - defaults amounts to ``0.00`` and ``invoice_lines`` to ``[]`` — Pennylane's
    OCR will fill these post-import (the invoice lands as a "draft" in the
    user's Pennylane workspace);
  - computes ``deadline`` as ``invoice_date + default_payment_terms_days``
    (Net30 default, configurable in ``[pennylane]`` config).
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict

from necmesmailer.sink.adapter import (
    InvoiceSinkAdapter,
    InvoiceSinkError,
    SinkAuthError,
    SinkConflictError,
    SinkPermissionError,
    SinkRateLimitError,
    SinkSupplierNotFoundError,
    SinkTransportError,
    SinkValidationError,
)
from necmesmailer.sink.types import SinkPushResult

# ---------------------------------------------------------------------------
# Module-level constants (RESEARCH.md Pattern 2)
# ---------------------------------------------------------------------------

_PUSH_CONNECT_TIMEOUT = 5.0
_PUSH_READ_TIMEOUT = 30.0
_PUSH_WRITE_TIMEOUT = 30.0
_PUSH_POOL_TIMEOUT = 5.0
_MAX_KEEPALIVE_CONNECTIONS = 4
_MAX_CONNECTIONS = 8
_RETRY_BACKOFFS: tuple[float, ...] = (1.0, 2.0, 4.0, 8.0)  # D-16
_RETRYABLE_STATUS = frozenset({500, 502, 503, 504, 429})
_RETRY_AFTER_CAP_SECONDS = 30.0  # T-05-02-06 — cap absurd server values
_MAX_PDF_BYTES = 100_000_000  # T-05-02-02 — Pennylane server-side limit
_BEARER_PATTERN = re.compile(r"Bearer [A-Za-z0-9_.\-]+")  # T-05-02-03
_DEFAULT_PAYMENT_TERMS_DAYS = 30  # SPIKE-PAYLOAD-NOTES.md decision


# ---------------------------------------------------------------------------
# Response models (Pydantic v2)
# ---------------------------------------------------------------------------


class _PennylaneAttachmentResponse(BaseModel):
    """Response from POST /file_attachments (201).

    Empirical shape from Wave-0 spike: id is a NUMERIC INT (e.g. 44499550208),
    not a UUID string. ``extra="ignore"`` tolerates future Pennylane additions.
    """

    model_config = ConfigDict(extra="ignore")
    id: int
    filename: str | None = None
    url: str | None = None


class _PennylaneSupplierInvoiceResponse(BaseModel):
    """Response from POST /supplier_invoices/import (201)."""

    model_config = ConfigDict(extra="ignore")
    id: int
    status: str | None = None


class _PennylaneErrorEnvelope(BaseModel):
    """Standard Pennylane 4xx/5xx error envelope.

    Observed shapes:
      ``{"error": "unauthorized", "message": "..."}`` (4xx)
      ``{"code": "NotExistRequiredKey", "message": "Missing required fields: ..."}`` (422)
    """

    model_config = ConfigDict(extra="ignore")
    error: str | None = None
    message: str | None = None
    code: str | None = None


# ---------------------------------------------------------------------------
# PennylaneSinkAdapter
# ---------------------------------------------------------------------------


class PennylaneSinkAdapter(InvoiceSinkAdapter):
    """Pennylane Company API v2 sink adapter — see module docstring."""

    def __init__(self, *, token: str, base_url: str, mailbox_name: str) -> None:
        # T-05-02-01 — refuse non-HTTPS at construction; defense-in-depth for
        # any future config-injection attempt.
        if not base_url.startswith("https://"):
            raise ValueError(f"Pennylane base_url must use HTTPS, got: {base_url!r}")
        # T-05-01-01 — token private, NEVER in __repr__/__str__/error messages.
        self._token = token
        self._base_url = base_url.rstrip("/")
        self._mailbox_name = mailbox_name
        self._client = httpx.Client(
            base_url=self._base_url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
            timeout=httpx.Timeout(
                connect=_PUSH_CONNECT_TIMEOUT,
                read=_PUSH_READ_TIMEOUT,
                write=_PUSH_WRITE_TIMEOUT,
                pool=_PUSH_POOL_TIMEOUT,
            ),
            limits=httpx.Limits(
                max_keepalive_connections=_MAX_KEEPALIVE_CONNECTIONS,
                max_connections=_MAX_CONNECTIONS,
            ),
        )
        self._closed = False

    # ---------------------------------------------------------------- dunder

    def __repr__(self) -> str:
        # T-05-01-01 — no token, no Bearer header substring
        return f"PennylaneSinkAdapter(mailbox={self._mailbox_name!r})"

    def __str__(self) -> str:
        return self.__repr__()

    # ---------------------------------------------------------------- public

    def push(
        self,
        pdf_path: Path,
        *,
        message_id: str,
        company_name: str | None = None,
        invoice_date: str | None = None,
    ) -> SinkPushResult:
        """Push ``pdf_path`` to the configured Pennylane workspace.

        Three steps (per D-15 + SPIKE-PAYLOAD-NOTES.md):
          1. POST /file_attachments (multipart, PDF) → attachment_id.
          2. GET /suppliers?name=<encoded> → supplier_id (first match).
          3. POST /supplier_invoices/import (heavy 7-field payload) → invoice_id.

        Args:
            pdf_path: Path to the rendered PDF on disk (must exist).
            message_id: Email message id — passed through for caller's state-db
                round-trip; not sent to Pennylane.
            company_name: LLM-extracted company name (used to resolve supplier_id).
            invoice_date: ISO date string (YYYY-MM-DD) used as the invoice ``date``
                + base for ``deadline`` computation. If ``None``, defaults to today.

        Returns:
            ``SinkPushResult(ok=True, attachment_id, invoice_id)`` on success;
            ``SinkPushResult(ok=False, attachment_id, error)`` on failure.
            The partial ``attachment_id`` lets the caller skip step 1 on retry.

        Raises:
            FileNotFoundError: ``pdf_path`` does not exist.
        """
        if not pdf_path.exists():
            raise FileNotFoundError(f"PDF not found: {pdf_path}")

        # T-05-02-02 — pre-flight size check (avoid 100 MB upload only to be
        # rejected server-side).
        size = pdf_path.stat().st_size
        if size > _MAX_PDF_BYTES:
            return SinkPushResult(
                ok=False,
                error=(
                    f"PDF > 100 MB ({size} octets) — trop volumineux pour Pennylane"
                ),
            )

        partial_attachment_id: int | None = None
        try:
            partial_attachment_id = self._upload_file_attachment(pdf_path)
            supplier_id = self._resolve_supplier_id(company_name or "")
            invoice_id = self._import_supplier_invoice(
                attachment_id=partial_attachment_id,
                supplier_id=supplier_id,
                invoice_date=invoice_date or date.today().isoformat(),
            )
            return SinkPushResult(
                ok=True,
                attachment_id=str(partial_attachment_id),
                invoice_id=str(invoice_id),
            )
        except InvoiceSinkError as exc:
            return SinkPushResult(
                ok=False,
                attachment_id=(
                    str(partial_attachment_id)
                    if partial_attachment_id is not None
                    else None
                ),
                error=self._sanitize(str(exc)),
            )

    def health_check(self) -> None:
        """GET /me — D-22. Returns None on 200; raises on auth/permission/transport/other."""
        try:
            response = self._client.get("/me")
        except (httpx.ConnectError, httpx.TimeoutException) as exc:
            raise SinkTransportError(
                self._sanitize(f"Pennylane API injoignable: {exc}")
            ) from exc

        if response.status_code == 200:
            return None
        if response.status_code == 401:
            raise SinkAuthError(
                "token invalide",
                status=401,
                body_snippet=self._sanitize(response.text[:500]),
            )
        if response.status_code == 403:
            raise SinkPermissionError(
                "accès refusé — plan Essentiel ou supérieur requis ?",
                status=403,
                body_snippet=self._sanitize(response.text[:500]),
            )
        raise SinkValidationError(
            f"réponse inattendue: HTTP {response.status_code}",
            status=response.status_code,
            body_snippet=self._sanitize(response.text[:500]),
        )

    def close(self) -> None:
        """Close the underlying httpx.Client (Pitfall 4 — long-lived TUI sessions)."""
        if self._closed:
            return
        self._client.close()
        self._closed = True

    # ---------------------------------------------------------------- internal

    def _upload_file_attachment(self, pdf_path: Path) -> int:
        """POST /file_attachments (multipart). Returns the numeric attachment id."""

        def _post() -> httpx.Response:
            # Re-open the file on each retry — httpx consumes the file handle.
            with pdf_path.open("rb") as fh:
                files = {"file": (pdf_path.name, fh.read(), "application/pdf")}
            return self._client.post("/file_attachments", files=files)

        response = self._with_retry(_post)
        if response.status_code == 201 or response.status_code == 200:
            parsed = _PennylaneAttachmentResponse.model_validate(response.json())
            return parsed.id
        self._raise_for_response(response, context="POST /file_attachments")
        raise AssertionError("unreachable")  # pragma: no cover — _raise_for_response

    def _resolve_supplier_id(self, company_name: str) -> int:
        """GET /suppliers?name=<encoded>. Returns the first match's id.

        Raises:
            SinkSupplierNotFoundError: zero matches.
        """
        encoded = quote(company_name)

        def _get() -> httpx.Response:
            return self._client.get(f"/suppliers?name={encoded}")

        response = self._with_retry(_get)
        if response.status_code not in (200, 201):
            self._raise_for_response(response, context="GET /suppliers")
        body = response.json()
        # Pennylane returns either {"suppliers": [...]} or just a list — be defensive.
        suppliers = body.get("suppliers", []) if isinstance(body, dict) else list(body)
        if not suppliers:
            raise SinkSupplierNotFoundError(
                f"fournisseur introuvable: {company_name!r} — "
                f"créer manuellement dans Pennylane d'abord",
                status=200,
            )
        first = suppliers[0]
        return int(first["id"])

    def _import_supplier_invoice(
        self, *, attachment_id: int, supplier_id: int, invoice_date: str
    ) -> int:
        """POST /supplier_invoices/import (heavy 7-field payload). Returns invoice id."""
        payload = self._build_import_payload(
            attachment_id=attachment_id,
            supplier_id=supplier_id,
            invoice_date=invoice_date,
        )

        def _post() -> httpx.Response:
            return self._client.post("/supplier_invoices/import", json=payload)

        response = self._with_retry(_post)
        if response.status_code in (200, 201):
            parsed = _PennylaneSupplierInvoiceResponse.model_validate(response.json())
            return parsed.id
        # 422 with duplicate marker → Conflict (Pitfall 2)
        if response.status_code == 422 and self._is_duplicate_error(response):
            raise SinkConflictError(
                "PDF déjà présent dans Pennylane",
                status=422,
                body_snippet=self._sanitize(response.text[:500]),
            )
        self._raise_for_response(response, context="POST /supplier_invoices/import")
        raise AssertionError("unreachable")  # pragma: no cover

    def _build_import_payload(
        self,
        *,
        attachment_id: int,
        supplier_id: int,
        invoice_date: str,
    ) -> dict[str, Any]:
        """Build the heavy 7-field import payload per SPIKE-PAYLOAD-NOTES.md.

        Wave-0 spike empirically confirmed that minimal payloads
        (``{file_attachment_id}`` and ``{file_attachment_id, import_as_incomplete}``)
        return 400 ``NotExistRequiredKey``. The v2 supplier endpoint REQUIRES all
        seven fields. sparkCli currently doesn't extract amounts via the LLM, so
        we default them to zero and Pennylane's OCR fills them post-import
        (the invoice lands as a draft in the user's workspace).
        """
        # Parse invoice_date to compute deadline = date + Net30.
        try:
            base = date.fromisoformat(invoice_date)
        except (ValueError, TypeError):
            base = date.today()
        deadline = base + timedelta(days=_DEFAULT_PAYMENT_TERMS_DAYS)

        return {
            "file_attachment_id": attachment_id,
            "supplier_id": supplier_id,
            "date": invoice_date,
            "deadline": deadline.isoformat(),
            # Pennylane treats amounts as strings; 0.00 means "draft, fill via OCR".
            "currency_amount_before_tax": "0.00",
            "currency_amount": "0.00",
            "currency_tax": "0.00",
            "invoice_lines": [],
        }

    # ------------------------------------------------------------ retry loop

    def _with_retry(self, call: Callable[[], httpx.Response]) -> httpx.Response:
        """Retry on 5xx / 429 / connection errors with bounded backoffs (D-16).

        Returns the first response that is 2xx OR 4xx (caller maps 4xx terminally).
        Raises SinkRateLimitError on persistent 429; SinkTransportError on
        persistent 5xx / connection.
        """
        total_attempts = len(_RETRY_BACKOFFS)
        last_error: Exception | None = None
        for i in range(total_attempts):
            try:
                response = call()
            except (
                httpx.ConnectError,
                httpx.ReadTimeout,
                httpx.WriteTimeout,
                httpx.TimeoutException,
            ) as exc:
                last_error = exc
                if i == total_attempts - 1:
                    raise SinkTransportError(
                        self._sanitize(f"Pennylane network error: {exc}"),
                    ) from exc
                time.sleep(_RETRY_BACKOFFS[i])
                continue

            if response.status_code == 429:
                last_error = None
                if i == total_attempts - 1:
                    raise SinkRateLimitError(
                        "Pennylane rate limit (429) — trop de requêtes",
                        status=429,
                        body_snippet=self._sanitize(response.text[:500]),
                    )
                raw_after = response.headers.get("retry-after")
                try:
                    delay = (
                        float(raw_after)
                        if raw_after is not None
                        else _RETRY_BACKOFFS[i]
                    )
                except ValueError:
                    delay = _RETRY_BACKOFFS[i]
                delay = min(delay, _RETRY_AFTER_CAP_SECONDS)
                time.sleep(delay)
                continue

            if response.status_code in _RETRYABLE_STATUS:
                last_error = None
                if i == total_attempts - 1:
                    raise SinkTransportError(
                        f"Pennylane indisponible (HTTP {response.status_code})",
                        status=response.status_code,
                        body_snippet=self._sanitize(response.text[:500]),
                    )
                time.sleep(_RETRY_BACKOFFS[i])
                continue

            # 2xx or non-retryable 4xx — caller maps.
            return response

        # Shouldn't get here, but defend.
        raise SinkTransportError(self._sanitize(f"max retries exceeded: {last_error}"))

    # ---------------------------------------------------------- error mapping

    def _raise_for_response(self, response: httpx.Response, *, context: str) -> None:
        """Central error mapping for non-2xx responses (T-05-02-07)."""
        status = response.status_code
        body = self._sanitize(response.text[:500])
        envelope = self._parse_error_envelope(response)
        code = envelope.code or envelope.error
        msg = envelope.message or body

        if status == 401:
            raise SinkAuthError(
                f"token invalide ({context})",
                status=401,
                body_snippet=body,
                pennylane_error_code=code,
            )
        if status == 403:
            raise SinkPermissionError(
                f"accès refusé ({context}) — plan Essentiel ou supérieur requis ?",
                status=403,
                body_snippet=body,
                pennylane_error_code=code,
            )
        if status == 409:
            raise SinkConflictError(
                f"conflit ({context}): {self._sanitize(msg)}",
                status=409,
                body_snippet=body,
                pennylane_error_code=code,
            )
        if status == 422:
            # duplicate already checked in _import_supplier_invoice; here it's
            # a real validation failure.
            raise SinkValidationError(
                f"validation Pennylane échouée ({context}): {self._sanitize(msg)}",
                status=422,
                body_snippet=body,
                pennylane_error_code=code,
            )
        raise SinkValidationError(
            f"réponse inattendue HTTP {status} ({context}): {self._sanitize(msg)}",
            status=status,
            body_snippet=body,
            pennylane_error_code=code,
        )

    def _parse_error_envelope(
        self, response: httpx.Response
    ) -> _PennylaneErrorEnvelope:
        try:
            return _PennylaneErrorEnvelope.model_validate(response.json())
        except Exception:
            return _PennylaneErrorEnvelope()

    def _is_duplicate_error(self, response: httpx.Response) -> bool:
        try:
            body = response.json()
        except Exception:
            return False
        if not isinstance(body, dict):
            return False
        error_field = (body.get("error") or "").lower()
        message_field = (body.get("message") or "").lower()
        code_field = (body.get("code") or "").lower()
        markers = ("duplicate", "already exists", "déjà présent", "deja present")
        for field in (error_field, message_field, code_field):
            for marker in markers:
                if marker in field:
                    return True
        return False

    def _sanitize(self, text: str) -> str:
        """Strip any ``Bearer <token>`` substring + truncate to 500 chars (T-05-02-03)."""
        return _BEARER_PATTERN.sub("Bearer <redacted>", text)[:500]

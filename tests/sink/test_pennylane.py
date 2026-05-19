"""Tests for necmesmailer.sink.pennylane — PennylaneSinkAdapter (Plan 05-02).

Covers (SINK-03, SINK-05, SINK-06, CFG-08):
- Construction: HTTPS guard (T-05-02-01), __repr__/__str__ never leak token (T-05-01-01).
- Happy path: file_attachments upload (multipart) + supplier_invoices/import (heavy payload
  per SPIKE-PAYLOAD-NOTES.md) + GET /suppliers?name=... resolver.
- Terminal 4xx (401/403/422/422-duplicate) — no retry (D-16).
- Retryable paths (429 / 5xx / connection) with 1s/2s/4s/8s backoffs, retry-after
  honored + capped at 30s (T-05-02-06).
- Pre-flight refusal: PDFs > 100 MB (T-05-02-02).
- Health check: 200 → None, 401 → SinkAuthError, 403 → SinkPermissionError, network →
  SinkTransportError, unexpected → SinkValidationError.
- Token-leak regressions: __repr__, __str__, error messages all strip the bearer (T-05-02-03).
- close() idempotent.
- Build import payload: heavy 7-field shape per SPIKE-PAYLOAD-NOTES.md.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest

from necmesmailer.sink.adapter import (
    SinkAuthError,
    SinkPermissionError,
    SinkSupplierNotFoundError,
    SinkTransportError,
    SinkValidationError,
)
from necmesmailer.sink.pennylane import PennylaneSinkAdapter


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_adapter(
    handler,
    token: str = "tk-test",
    base_url: str = "https://app.pennylane.com/api/external/v2",
    mailbox_name: str = "boite1",
) -> PennylaneSinkAdapter:
    """Build a PennylaneSinkAdapter wired to httpx.MockTransport(handler).

    The handler receives requests whose ``request.url.path`` is the FULL path
    starting at the host root (e.g. ``/api/external/v2/file_attachments``).
    Tests should use ``_endpoint`` below to compare against the last path segment.
    """
    adapter = PennylaneSinkAdapter(
        token=token, base_url=base_url, mailbox_name=mailbox_name
    )
    # Replace the real httpx.Client with one wired to a MockTransport so we
    # exercise the same client machinery (retries, headers, content-type).
    adapter._client.close()
    adapter._client = httpx.Client(
        base_url=base_url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        },
        transport=httpx.MockTransport(handler),
    )
    return adapter


def _endpoint(request: httpx.Request) -> str:
    """Return the API endpoint after the ``/api/external/v2`` base.

    Lets tests assert on ``"file_attachments"`` regardless of base_url prefix.
    """
    path = request.url.path
    # Strip the base path prefix if present
    base_prefix = "/api/external/v2"
    if path.startswith(base_prefix):
        path = path[len(base_prefix) :]
    return path


def _make_pdf(tmp_path: Path, contents: bytes = b"%PDF-1.4\nhello\n") -> Path:
    pdf = tmp_path / "invoice.pdf"
    pdf.write_bytes(contents)
    return pdf


# ---------------------------------------------------------------------------
# Construction
# ---------------------------------------------------------------------------


class TestConstruction:
    def test_repr_excludes_token(self) -> None:
        adapter = PennylaneSinkAdapter(
            token="tk-supersecret-1234",
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="boite1",
        )
        try:
            r = repr(adapter)
            assert r == "PennylaneSinkAdapter(mailbox='boite1')"
            assert "tk-supersecret-1234" not in r
            assert "Bearer" not in r
        finally:
            adapter.close()

    def test_str_excludes_token(self) -> None:
        adapter = PennylaneSinkAdapter(
            token="tk-supersecret-1234",
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="boite1",
        )
        try:
            assert "tk-supersecret-1234" not in str(adapter)
            assert "Bearer" not in str(adapter)
        finally:
            adapter.close()

    def test_constructor_refuses_non_https_base_url(self) -> None:
        with pytest.raises(ValueError, match="HTTPS"):
            PennylaneSinkAdapter(
                token="x",
                base_url="http://insecure.example/v2",
                mailbox_name="b",
            )

    def test_constructor_accepts_https_base_url(self) -> None:
        adapter = PennylaneSinkAdapter(
            token="x",
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="b",
        )
        adapter.close()  # no raise


# ---------------------------------------------------------------------------
# Push — happy path
# ---------------------------------------------------------------------------


class TestPushHappyPath:
    def test_push_uploads_pdf_resolves_supplier_then_imports_invoice(
        self, tmp_path: Path
    ) -> None:
        pdf = _make_pdf(tmp_path)
        call_log: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            call_log.append(f"{request.method} {_endpoint(request)}")
            if _endpoint(request) == "/file_attachments":
                assert b'name="file"' in request.content
                return httpx.Response(
                    201,
                    json={
                        "id": 44499550208,
                        "filename": "invoice.pdf",
                        "url": "https://app.pennylane.com/blob/x",
                    },
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(
                    200, json={"suppliers": [{"id": 42, "name": "Acme"}]}
                )
            if _endpoint(request) == "/supplier_invoices/import":
                body = request.read()
                # heavy payload — see SPIKE-PAYLOAD-NOTES.md
                assert b"file_attachment_id" in body
                assert b"supplier_id" in body
                assert b"date" in body
                assert b"deadline" in body
                return httpx.Response(201, json={"id": 4431})
            return httpx.Response(404)

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf,
                message_id="<m1@x>",
                company_name="Acme",
                invoice_date="2026-05-12",
            )
        finally:
            adapter.close()

        assert result.ok is True
        assert result.attachment_id == "44499550208"
        assert result.invoice_id == "4431"
        # supplier resolved BEFORE supplier_invoices/import
        assert call_log[0] == "POST /file_attachments"
        assert "GET /suppliers" in call_log[1]
        assert call_log[2] == "POST /supplier_invoices/import"

    def test_push_authorization_header_present(self, tmp_path: Path) -> None:
        pdf = _make_pdf(tmp_path)
        seen_auth: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_auth.append(request.headers.get("authorization", ""))
            if _endpoint(request) == "/file_attachments":
                return httpx.Response(
                    201,
                    json={"id": 1, "filename": "x.pdf", "url": "https://x"},
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(200, json={"suppliers": [{"id": 2, "name": "X"}]})
            return httpx.Response(201, json={"id": 3})

        adapter = _make_adapter(handler, token="tk-test")
        try:
            adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert all(h == "Bearer tk-test" for h in seen_auth)

    def test_push_multipart_content_type(self, tmp_path: Path) -> None:
        pdf = _make_pdf(tmp_path)
        recorded: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                recorded["content"] = request.content
                return httpx.Response(
                    201, json={"id": 1, "filename": "x.pdf", "url": "https://x"}
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(200, json={"suppliers": [{"id": 2, "name": "X"}]})
            return httpx.Response(201, json={"id": 3})

        adapter = _make_adapter(handler)
        try:
            adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert b'name="file"' in recorded["content"]
        assert b"application/pdf" in recorded["content"]


# ---------------------------------------------------------------------------
# Push — terminal 4xx (D-16)
# ---------------------------------------------------------------------------


class TestPushTerminalErrors:
    def test_push_401_returns_auth_error_result(self, tmp_path: Path) -> None:
        pdf = _make_pdf(tmp_path)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401, json={"error": "unauthorized", "message": "Invalid token"}
            )

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is False
        assert result.error is not None
        low = result.error.lower()
        assert "token" in low or "401" in low or "invalide" in low

    def test_push_403_returns_permission_error_mentions_essentiel(
        self, tmp_path: Path
    ) -> None:
        pdf = _make_pdf(tmp_path)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                403, json={"error": "forbidden", "message": "insufficient plan"}
            )

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is False
        assert result.error is not None
        assert "Essentiel" in result.error

    def test_push_422_returns_validation_error(self, tmp_path: Path) -> None:
        pdf = _make_pdf(tmp_path)

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                return httpx.Response(
                    201, json={"id": 1, "filename": "x.pdf", "url": "https://x"}
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(200, json={"suppliers": [{"id": 2, "name": "X"}]})
            return httpx.Response(
                422,
                json={"error": "unprocessable_entity", "message": "bad input"},
            )

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is False
        assert result.error is not None
        low = result.error.lower()
        assert "validation" in low or "invalide" in low or "422" in low

    def test_push_422_duplicate_returns_conflict_result(self, tmp_path: Path) -> None:
        pdf = _make_pdf(tmp_path)

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                return httpx.Response(
                    201, json={"id": 1, "filename": "x.pdf", "url": "https://x"}
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(200, json={"suppliers": [{"id": 2, "name": "X"}]})
            return httpx.Response(
                422,
                json={
                    "error": "duplicate",
                    "message": "file already exists in workspace",
                },
            )

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is False
        assert result.error is not None
        low = result.error.lower()
        assert (
            "déjà présent" in low
            or "deja present" in low
            or "already exists" in low
            or "déjà" in low
        )

    def test_push_no_retry_on_4xx(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pdf = _make_pdf(tmp_path)
        sleeps: list[float] = []
        monkeypatch.setattr(
            "necmesmailer.sink.pennylane.time.sleep", lambda d: sleeps.append(d)
        )

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(422, json={"error": "x", "message": "y"})

        adapter = _make_adapter(handler)
        try:
            adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        # 4xx is terminal — no sleep between retries
        assert sleeps == []

    def test_push_zero_supplier_matches_raises_supplier_not_found(
        self, tmp_path: Path
    ) -> None:
        pdf = _make_pdf(tmp_path)

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                return httpx.Response(
                    201, json={"id": 1, "filename": "x.pdf", "url": "https://x"}
                )
            if _endpoint(request) == "/suppliers":
                # zero matches
                return httpx.Response(200, json={"suppliers": []})
            return httpx.Response(404)

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf,
                message_id="<m@x>",
                company_name="UnknownCo",
                invoice_date="2026-01-01",
            )
        finally:
            adapter.close()
        assert result.ok is False
        assert result.error is not None
        assert (
            "fournisseur" in result.error.lower() or "supplier" in result.error.lower()
        )
        assert "UnknownCo" in result.error


# ---------------------------------------------------------------------------
# Push — retryable paths (5xx / 429 / connection)
# ---------------------------------------------------------------------------


class TestPushRetryablePaths:
    def test_push_429_retries_then_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pdf = _make_pdf(tmp_path)
        sleeps: list[float] = []
        monkeypatch.setattr(
            "necmesmailer.sink.pennylane.time.sleep", lambda d: sleeps.append(d)
        )
        state = {"attempts": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                state["attempts"] += 1
                if state["attempts"] < 3:
                    return httpx.Response(
                        429,
                        headers={"retry-after": "1"},
                        json={"error": "rate_limited", "message": "..."},
                    )
                return httpx.Response(
                    201, json={"id": 1, "filename": "x.pdf", "url": "https://x"}
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(200, json={"suppliers": [{"id": 2, "name": "X"}]})
            return httpx.Response(201, json={"id": 3})

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is True
        assert state["attempts"] >= 3
        assert len(sleeps) >= 2

    def test_push_429_honors_retry_after_header(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pdf = _make_pdf(tmp_path)
        sleeps: list[float] = []
        monkeypatch.setattr(
            "necmesmailer.sink.pennylane.time.sleep", lambda d: sleeps.append(d)
        )
        state = {"i": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                state["i"] += 1
                if state["i"] == 1:
                    return httpx.Response(
                        429, headers={"retry-after": "2"}, json={"error": "x"}
                    )
                return httpx.Response(
                    201, json={"id": 1, "filename": "x.pdf", "url": "https://x"}
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(200, json={"suppliers": [{"id": 2, "name": "X"}]})
            return httpx.Response(201, json={"id": 3})

        adapter = _make_adapter(handler)
        try:
            adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert 2.0 in sleeps

    def test_push_429_caps_retry_after_at_30s(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pdf = _make_pdf(tmp_path)
        sleeps: list[float] = []
        monkeypatch.setattr(
            "necmesmailer.sink.pennylane.time.sleep", lambda d: sleeps.append(d)
        )
        state = {"i": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                state["i"] += 1
                if state["i"] == 1:
                    return httpx.Response(
                        429,
                        headers={"retry-after": "999"},
                        json={"error": "x"},
                    )
                return httpx.Response(
                    201, json={"id": 1, "filename": "x.pdf", "url": "https://x"}
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(200, json={"suppliers": [{"id": 2, "name": "X"}]})
            return httpx.Response(201, json={"id": 3})

        adapter = _make_adapter(handler)
        try:
            adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        # Cap is 30.0
        assert 30.0 in sleeps
        # Definitely NOT 999
        assert 999.0 not in sleeps

    def test_push_429_exhausts_retries_returns_rate_limit_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pdf = _make_pdf(tmp_path)
        monkeypatch.setattr("necmesmailer.sink.pennylane.time.sleep", lambda _: None)
        attempts = {"n": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                attempts["n"] += 1
                return httpx.Response(
                    429, headers={"retry-after": "1"}, json={"error": "rate_limited"}
                )
            return httpx.Response(404)

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is False
        assert result.error is not None
        low = result.error.lower()
        assert "429" in low or "rate" in low or "limit" in low or "trop" in low
        # 4 attempts total (initial + 3 retries)
        assert attempts["n"] == 4

    def test_push_500_retries_then_succeeds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pdf = _make_pdf(tmp_path)
        monkeypatch.setattr("necmesmailer.sink.pennylane.time.sleep", lambda _: None)
        state = {"i": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                state["i"] += 1
                if state["i"] < 2:
                    return httpx.Response(500, text="server error")
                return httpx.Response(
                    201, json={"id": 1, "filename": "x.pdf", "url": "https://x"}
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(200, json={"suppliers": [{"id": 2, "name": "X"}]})
            return httpx.Response(201, json={"id": 3})

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is True

    def test_push_connection_error_retries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pdf = _make_pdf(tmp_path)
        monkeypatch.setattr("necmesmailer.sink.pennylane.time.sleep", lambda _: None)
        state = {"i": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if _endpoint(request) == "/file_attachments":
                state["i"] += 1
                if state["i"] == 1:
                    raise httpx.ConnectError("connection refused")
                return httpx.Response(
                    201, json={"id": 1, "filename": "x.pdf", "url": "https://x"}
                )
            if _endpoint(request) == "/suppliers":
                return httpx.Response(200, json={"suppliers": [{"id": 2, "name": "X"}]})
            return httpx.Response(201, json={"id": 3})

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is True

    def test_push_persistent_5xx_returns_transport_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pdf = _make_pdf(tmp_path)
        monkeypatch.setattr("necmesmailer.sink.pennylane.time.sleep", lambda _: None)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="unavailable")

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is False
        assert result.error is not None
        low = result.error.lower()
        assert (
            "503" in low
            or "indisponible" in low
            or "transport" in low
            or "unreachable" in low
            or "injoignable" in low
            or "5" in low
        )


# ---------------------------------------------------------------------------
# Push — pre-flight refusals
# ---------------------------------------------------------------------------


class TestPushPreFlight:
    def test_push_refuses_oversized_pdf(self, tmp_path: Path) -> None:
        pdf = tmp_path / "big.pdf"
        pdf.touch()
        # truncate to 100 MB + 1 byte without writing all bytes
        os.truncate(pdf, 100_000_001)
        call_log: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            call_log.append(_endpoint(request))
            return httpx.Response(201, json={"id": 1})

        adapter = _make_adapter(handler)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.ok is False
        assert result.error is not None
        low = result.error.lower()
        assert (
            "100 mb" in low
            or "100mb" in low
            or "trop volumineux" in low
            or "trop" in low
        )
        assert call_log == []

    def test_push_raises_file_not_found_for_missing_path(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(201)

        adapter = _make_adapter(handler)
        try:
            with pytest.raises(FileNotFoundError):
                adapter.push(
                    tmp_path / "nonexistent.pdf",
                    message_id="<m@x>",
                    company_name="X",
                    invoice_date="2026-01-01",
                )
        finally:
            adapter.close()


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


class TestHealthCheck:
    def test_health_check_200_returns_none(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert _endpoint(request) == "/me"
            return httpx.Response(200, json={"id": 1, "email": "x@y.z"})

        adapter = _make_adapter(handler)
        try:
            assert adapter.health_check() is None
        finally:
            adapter.close()

    def test_health_check_401_raises_auth(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "unauthorized"})

        adapter = _make_adapter(handler)
        try:
            with pytest.raises(SinkAuthError):
                adapter.health_check()
        finally:
            adapter.close()

    def test_health_check_403_raises_permission(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(403, json={"error": "forbidden"})

        adapter = _make_adapter(handler)
        try:
            with pytest.raises(SinkPermissionError) as exc:
                adapter.health_check()
            assert "Essentiel" in str(exc.value)
        finally:
            adapter.close()

    def test_health_check_network_error_raises_transport(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        adapter = _make_adapter(handler)
        try:
            with pytest.raises(SinkTransportError):
                adapter.health_check()
        finally:
            adapter.close()

    def test_health_check_unexpected_status_raises_validation(
        self, tmp_path: Path
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(418, text="teapot")

        adapter = _make_adapter(handler)
        try:
            with pytest.raises(SinkValidationError):
                adapter.health_check()
        finally:
            adapter.close()


# ---------------------------------------------------------------------------
# Token-leak regression (T-05-01-01, T-05-02-03)
# ---------------------------------------------------------------------------


class TestTokenLeakRegression:
    def test_token_never_in_push_result_error_4xx(
        self, tmp_path: Path, pennylane_test_token: str
    ) -> None:
        pdf = _make_pdf(tmp_path)

        def handler(request: httpx.Request) -> httpx.Response:
            # reflect the bearer in the body (cruelly)
            return httpx.Response(
                401,
                json={
                    "error": "unauthorized",
                    "message": f"Bearer {pennylane_test_token} is invalid",
                },
            )

        adapter = _make_adapter(handler, token=pennylane_test_token)
        try:
            result = adapter.push(
                pdf, message_id="<m@x>", company_name="X", invoice_date="2026-01-01"
            )
        finally:
            adapter.close()
        assert result.error is not None
        # T-05-02-03 — Bearer regex stripped
        assert pennylane_test_token not in result.error

    def test_repr_never_includes_token(self, pennylane_test_token: str) -> None:
        adapter = PennylaneSinkAdapter(
            token=pennylane_test_token,
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="boite1",
        )
        try:
            assert pennylane_test_token not in repr(adapter)
        finally:
            adapter.close()

    def test_str_never_includes_token(self, pennylane_test_token: str) -> None:
        adapter = PennylaneSinkAdapter(
            token=pennylane_test_token,
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="boite1",
        )
        try:
            assert pennylane_test_token not in str(adapter)
        finally:
            adapter.close()


# ---------------------------------------------------------------------------
# close() idempotence (Pitfall 4)
# ---------------------------------------------------------------------------


class TestClose:
    def test_close_closes_httpx_client(self) -> None:
        adapter = PennylaneSinkAdapter(
            token="x",
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="b",
        )
        close_mock = MagicMock()
        adapter._client.close = close_mock  # type: ignore[method-assign]
        adapter.close()
        close_mock.assert_called_once()

    def test_close_is_idempotent(self) -> None:
        adapter = PennylaneSinkAdapter(
            token="x",
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="b",
        )
        adapter.close()
        # Second call must NOT raise
        adapter.close()


# ---------------------------------------------------------------------------
# _build_import_payload — heavy 7-field shape per SPIKE-PAYLOAD-NOTES.md
# ---------------------------------------------------------------------------


class TestBuildImportPayload:
    def test_build_import_payload_includes_all_seven_required_fields(self) -> None:
        adapter = PennylaneSinkAdapter(
            token="x",
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="b",
        )
        try:
            payload = adapter._build_import_payload(
                attachment_id=42, supplier_id=7, invoice_date="2026-05-12"
            )
        finally:
            adapter.close()
        # Seven mandatory fields per spike (plus file_attachment_id which is implicit)
        assert payload["file_attachment_id"] == 42
        assert payload["supplier_id"] == 7
        assert payload["date"] == "2026-05-12"
        assert "deadline" in payload
        assert "currency_amount_before_tax" in payload
        assert "currency_amount" in payload
        assert "currency_tax" in payload
        assert "invoice_lines" in payload

    def test_build_import_payload_deadline_defaults_to_net30(self) -> None:
        adapter = PennylaneSinkAdapter(
            token="x",
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="b",
        )
        try:
            payload = adapter._build_import_payload(
                attachment_id=1, supplier_id=2, invoice_date="2026-05-01"
            )
        finally:
            adapter.close()
        # 2026-05-01 + 30 days → 2026-05-31
        assert payload["deadline"] == "2026-05-31"

    def test_build_import_payload_amounts_default_to_zero(self) -> None:
        adapter = PennylaneSinkAdapter(
            token="x",
            base_url="https://app.pennylane.com/api/external/v2",
            mailbox_name="b",
        )
        try:
            payload = adapter._build_import_payload(
                attachment_id=1, supplier_id=2, invoice_date="2026-05-01"
            )
        finally:
            adapter.close()
        # necmesmailer does not extract amounts → defaults of 0
        assert payload["currency_amount_before_tax"] in ("0.00", 0, 0.0)
        assert payload["currency_amount"] in ("0.00", 0, 0.0)
        assert payload["currency_tax"] in ("0.00", 0, 0.0)
        assert payload["invoice_lines"] == []


# ---------------------------------------------------------------------------
# _resolve_supplier_id helper
# ---------------------------------------------------------------------------


class TestResolveSupplierId:
    def test_resolve_supplier_id_returns_first_match_id(self, tmp_path: Path) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            assert _endpoint(request) == "/suppliers"
            return httpx.Response(
                200,
                json={
                    "suppliers": [
                        {"id": 7, "name": "Acme SAS"},
                        {"id": 8, "name": "Acme Other"},
                    ]
                },
            )

        adapter = _make_adapter(handler)
        try:
            sid = adapter._resolve_supplier_id("Acme")
        finally:
            adapter.close()
        assert sid == 7

    def test_resolve_supplier_id_zero_matches_raises_supplier_not_found(
        self, tmp_path: Path
    ) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"suppliers": []})

        adapter = _make_adapter(handler)
        try:
            with pytest.raises(SinkSupplierNotFoundError) as exc:
                adapter._resolve_supplier_id("UnknownCo")
            assert "UnknownCo" in str(exc.value)
        finally:
            adapter.close()

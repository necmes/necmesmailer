"""Unit tests for sparkcli.doctor — pre-flight checks with full mocking."""

from __future__ import annotations

import io
import subprocess
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sparkcli.config import load_settings
from sparkcli.doctor import (
    DoctorCheck,
    check_himalaya_config,
    check_himalaya_version,
    check_imap_tls,
    check_ollama_model,
    check_ollama_running,
    render_report,
    run_all_checks,
)

FIXTURE = Path("tests/fixtures/sample_config.toml")


# ---------------------------------------------------------------------------
# check_himalaya_version
# ---------------------------------------------------------------------------


def test_check_himalaya_version_pass():
    proc = subprocess.CompletedProcess(
        args=["himalaya", "--version"], returncode=0, stdout="himalaya 1.2.0\n", stderr=""
    )
    with patch("subprocess.run", return_value=proc):
        result = check_himalaya_version()
    assert result.status == "pass"
    assert "1.2.0" in result.detail


def test_check_himalaya_version_not_found():
    with patch("subprocess.run", side_effect=FileNotFoundError):
        result = check_himalaya_version()
    assert result.status == "fail"
    assert result.hint is not None
    assert "brew install himalaya" in result.hint


def test_check_himalaya_version_timeout():
    with patch(
        "subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="himalaya", timeout=5),
    ):
        result = check_himalaya_version()
    assert result.status == "fail"


# ---------------------------------------------------------------------------
# check_himalaya_config
# ---------------------------------------------------------------------------


def test_check_himalaya_config_skip_when_file_missing(tmp_path):
    nonexistent = tmp_path / "himalaya.toml"
    result = check_himalaya_config(nonexistent)
    assert result.status == "skip"


def test_check_himalaya_config_pass_when_account_list_returns_zero(tmp_path):
    cfg = tmp_path / "himalaya.toml"
    cfg.write_text("[accounts.test]\nemail = 'test@example.com'\n")
    proc = subprocess.CompletedProcess(
        args=[], returncode=0, stdout='["a","b"]', stderr=""
    )
    with patch("subprocess.run", return_value=proc):
        result = check_himalaya_config(cfg)
    assert result.status == "pass"
    assert "2 account(s)" in result.detail


# ---------------------------------------------------------------------------
# check_ollama_running
# ---------------------------------------------------------------------------


def _make_urlopen_mock(body: bytes):
    """Return a context-manager mock for urllib.request.urlopen."""
    response = MagicMock()
    response.read.return_value = body
    cm = MagicMock()
    cm.__enter__.return_value = response
    cm.__exit__.return_value = False
    return cm


def test_check_ollama_running_pass():
    body = b'{"models":[{"name":"qwen2.5vl:7b"}]}'
    with patch("urllib.request.urlopen", return_value=_make_urlopen_mock(body)):
        check, payload = check_ollama_running("http://localhost:11434")
    assert check.status == "pass"
    assert payload is not None
    assert len(payload["models"]) == 1


def test_check_ollama_running_fail_on_urlerror():
    with patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.URLError("connection refused"),
    ):
        check, payload = check_ollama_running("http://localhost:11434")
    assert check.status == "fail"
    assert payload is None
    assert check.hint is not None
    assert "ollama serve" in check.hint


# ---------------------------------------------------------------------------
# check_ollama_model
# ---------------------------------------------------------------------------


def test_check_ollama_model_pass_substring():
    payload = {"models": [{"name": "qwen2.5vl:7b"}]}
    result = check_ollama_model(payload, "qwen2.5vl:7b")
    assert result.status == "pass"


def test_check_ollama_model_pass_substring_with_latest_tag():
    # Pitfall 4: substring match must succeed when user pulled without explicit tag
    payload = {"models": [{"name": "qwen2.5vl:latest"}]}
    result = check_ollama_model(payload, "qwen2.5vl")
    assert result.status == "pass"


def test_check_ollama_model_skip_when_payload_none():
    result = check_ollama_model(None, "qwen2.5vl:7b")
    assert result.status == "skip"


# ---------------------------------------------------------------------------
# check_imap_tls
# ---------------------------------------------------------------------------


def test_check_imap_tls_pass():
    """Mock socket + ssl context to simulate a successful TLS handshake."""
    mock_tls_sock = MagicMock()
    mock_tls_sock.__enter__ = MagicMock(return_value=mock_tls_sock)
    mock_tls_sock.__exit__ = MagicMock(return_value=False)

    mock_raw_sock = MagicMock()
    mock_raw_sock.__enter__ = MagicMock(return_value=mock_raw_sock)
    mock_raw_sock.__exit__ = MagicMock(return_value=False)

    mock_ctx = MagicMock()
    mock_ctx.wrap_socket.return_value = mock_tls_sock

    with patch("socket.create_connection", return_value=mock_raw_sock), patch(
        "ssl.create_default_context", return_value=mock_ctx
    ):
        result = check_imap_tls("imap.gmail.com", 993, "boite1")

    assert result.status == "pass"
    assert "TLS OK" in result.detail


def test_check_imap_tls_fail_on_oserror():
    with patch(
        "socket.create_connection",
        side_effect=OSError("nodename nor servname provided"),
    ):
        result = check_imap_tls("imap.gmail.com", 993, "boite1")
    assert result.status == "fail"
    assert result.hint is not None
    assert "firewall" in result.hint


# ---------------------------------------------------------------------------
# run_all_checks
# ---------------------------------------------------------------------------


def test_run_all_checks_returns_one_imap_per_mailbox():
    settings = load_settings(FIXTURE)
    # The fixture has 2 mailboxes → expect himalaya + himalaya_config + ollama_running +
    # ollama_model + 2×imap = 6 checks total
    mock_checks = [
        DoctorCheck(name="Himalaya binary", status="pass", detail="version 1.2.0"),
        DoctorCheck(name="Himalaya config", status="skip", detail="not found"),
        DoctorCheck(name="Ollama running", status="fail", detail="unreachable"),
        DoctorCheck(name="Ollama model", status="skip", detail="skipped"),
        DoctorCheck(name="IMAP boite1", status="pass", detail="TLS OK"),
        DoctorCheck(name="IMAP boite2", status="pass", detail="TLS OK"),
    ]

    call_count = 0

    def fake_run_all_checks(s):
        return mock_checks

    # We call the real run_all_checks but mock each sub-check function
    with (
        patch(
            "sparkcli.doctor.check_himalaya_version",
            return_value=mock_checks[0],
        ),
        patch(
            "sparkcli.doctor.check_himalaya_config",
            return_value=mock_checks[1],
        ),
        patch(
            "sparkcli.doctor.check_ollama_running",
            return_value=(mock_checks[2], None),
        ),
        patch(
            "sparkcli.doctor.check_ollama_model",
            return_value=mock_checks[3],
        ),
        patch(
            "sparkcli.doctor.check_imap_tls",
            side_effect=[mock_checks[4], mock_checks[5]],
        ),
    ):
        results = run_all_checks(settings)

    assert len(results) == 6
    imap_checks = [r for r in results if "IMAP" in r.name]
    assert len(imap_checks) == 2


# ---------------------------------------------------------------------------
# render_report
# ---------------------------------------------------------------------------


def test_render_report_marks_fail_with_x(capsys):
    checks = [DoctorCheck(name="X", status="fail", detail="d", hint="h")]
    render_report(checks)
    captured = capsys.readouterr()
    # Unicode glyph [✗] must be present (ANSI codes wrap it but glyph is there)
    assert "✗" in captured.out


def test_render_report_marks_pass_with_checkmark(capsys):
    checks = [DoctorCheck(name="Y", status="pass", detail="ok")]
    render_report(checks)
    captured = capsys.readouterr()
    assert "✓" in captured.out


def test_render_report_marks_skip_with_tilde(capsys):
    checks = [DoctorCheck(name="Z", status="skip", detail="skipped")]
    render_report(checks)
    captured = capsys.readouterr()
    assert "~" in captured.out

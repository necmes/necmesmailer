"""Unit tests for necmesmailer.doctor — pre-flight checks with full mocking."""

from __future__ import annotations

import subprocess
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch


from necmesmailer.config import load_settings
from necmesmailer.doctor import (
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
        args=["himalaya", "--version"],
        returncode=0,
        stdout="himalaya 1.2.0\n",
        stderr="",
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

    with (
        patch("socket.create_connection", return_value=mock_raw_sock),
        patch("ssl.create_default_context", return_value=mock_ctx),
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
    # 2×ollama_model (text+vision) + 2×imap = 7 checks total
    mock_checks = [
        DoctorCheck(name="Himalaya binary", status="pass", detail="version 1.2.0"),
        DoctorCheck(name="Himalaya config", status="skip", detail="not found"),
        DoctorCheck(name="Ollama running", status="fail", detail="unreachable"),
        DoctorCheck(name="Ollama model", status="skip", detail="text"),
        DoctorCheck(name="Ollama model", status="skip", detail="vision"),
        DoctorCheck(name="IMAP boite1", status="pass", detail="TLS OK"),
        DoctorCheck(name="IMAP boite2", status="pass", detail="TLS OK"),
    ]

    with (
        patch(
            "necmesmailer.doctor.check_himalaya_version",
            return_value=mock_checks[0],
        ),
        patch(
            "necmesmailer.doctor.check_himalaya_config",
            return_value=mock_checks[1],
        ),
        patch(
            "necmesmailer.doctor.check_ollama_running",
            return_value=(mock_checks[2], None),
        ),
        patch(
            "necmesmailer.doctor.check_ollama_model",
            side_effect=[mock_checks[3], mock_checks[4]],
        ),
        patch(
            "necmesmailer.doctor.check_imap_tls",
            side_effect=[mock_checks[5], mock_checks[6]],
        ),
    ):
        results = run_all_checks(settings)

    assert len(results) == 7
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


# ---------------------------------------------------------------------------
# Phase 5 / Plan 05-02 — check_pennylane
# ---------------------------------------------------------------------------


def _pennylane_mailbox(token_source: str | None = "env"):
    """Build a MailboxConfig with the given Pennylane token source."""
    from necmesmailer.config import MailboxConfig

    return MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source=token_source,
    )


def _pennylane_cfg(base_url: str = "https://app.pennylane.com/api/external/v2"):
    from necmesmailer.config import PennylaneConfig

    return PennylaneConfig(base_url=base_url)


def test_check_pennylane_skip_when_token_source_none(tmp_path):
    """D-12: mailbox without token source → silent skip."""
    from necmesmailer.doctor import check_pennylane

    result = check_pennylane(_pennylane_mailbox(None), _pennylane_cfg())
    assert result.status == "skip"
    assert "non configuré" in result.detail or "non configure" in result.detail


def test_check_pennylane_fail_when_token_missing(tmp_path, monkeypatch):
    """Source set but env var / keyring entry missing → status='fail' (NOT skip)."""
    from necmesmailer.doctor import check_pennylane

    monkeypatch.delenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", raising=False)
    result = check_pennylane(_pennylane_mailbox("env"), _pennylane_cfg())
    assert result.status == "fail"
    assert "token" in result.detail.lower()
    # Hint nudges user to run necmesmailer add
    assert result.hint is not None
    assert "necmesmailer add" in result.hint


def test_check_pennylane_pass_on_200(tmp_path, monkeypatch):
    """Healthy probe → status='pass', detail includes base_url + 'token valide'."""
    from necmesmailer.doctor import check_pennylane

    monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", "tk-valid")
    with patch("necmesmailer.doctor.PennylaneSinkAdapter.health_check", return_value=None):
        result = check_pennylane(_pennylane_mailbox("env"), _pennylane_cfg())
    assert result.status == "pass"
    assert "app.pennylane.com" in result.detail
    assert "valide" in result.detail


def test_check_pennylane_fail_on_401(tmp_path, monkeypatch):
    """401 → status='fail', detail mentions invalid token, hint nudges regeneration."""
    from necmesmailer.doctor import check_pennylane
    from necmesmailer.sink.adapter import SinkAuthError

    monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", "tk-bad")
    with patch(
        "necmesmailer.doctor.PennylaneSinkAdapter.health_check",
        side_effect=SinkAuthError("token invalide", status=401),
    ):
        result = check_pennylane(_pennylane_mailbox("env"), _pennylane_cfg())
    assert result.status == "fail"
    assert "invalide" in result.detail.lower() or "401" in result.detail
    assert result.hint is not None


def test_check_pennylane_fail_on_403_mentions_essentiel(tmp_path, monkeypatch):
    """403 → status='fail', detail mentions plan Essentiel."""
    from necmesmailer.doctor import check_pennylane
    from necmesmailer.sink.adapter import SinkPermissionError

    monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", "tk")
    with patch(
        "necmesmailer.doctor.PennylaneSinkAdapter.health_check",
        side_effect=SinkPermissionError("no plan", status=403),
    ):
        result = check_pennylane(_pennylane_mailbox("env"), _pennylane_cfg())
    assert result.status == "fail"
    assert "Essentiel" in result.detail


def test_check_pennylane_fail_on_network_unreachable(tmp_path, monkeypatch):
    """Network error → status='fail', detail mentions injoignable/unreachable."""
    from necmesmailer.doctor import check_pennylane
    from necmesmailer.sink.adapter import SinkTransportError

    monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", "tk")
    with patch(
        "necmesmailer.doctor.PennylaneSinkAdapter.health_check",
        side_effect=SinkTransportError("network down"),
    ):
        result = check_pennylane(_pennylane_mailbox("env"), _pennylane_cfg())
    assert result.status == "fail"
    low = result.detail.lower()
    assert "injoignable" in low or "unreachable" in low or "transport" in low


def test_check_pennylane_fail_on_non_https_base_url(tmp_path, monkeypatch):
    """T-05-02-01 defense-in-depth: non-https base_url → status='fail' WITHOUT HTTP attempt."""
    from necmesmailer.doctor import check_pennylane

    monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", "tk")
    # No patching of health_check — must short-circuit before instantiating adapter
    result = check_pennylane(
        _pennylane_mailbox("env"), _pennylane_cfg(base_url="http://insecure.example/v2")
    )
    assert result.status == "fail"
    assert "HTTPS" in result.detail or "https" in result.detail


def test_run_all_checks_includes_pennylane_for_configured_mailboxes(
    tmp_path, monkeypatch
):
    """run_all_checks includes EXACTLY one Pennylane DoctorCheck per opt-in mailbox (D-12)."""
    from necmesmailer.config import (
        MailboxConfig,
        OutputConfig,
        PennylaneConfig,
        SparkCliSettings,
    )
    from necmesmailer.doctor import run_all_checks

    monkeypatch.setenv("NECMESMAILER_BOITE2_PENNYLANE_TOKEN", "tk-valid")
    settings = SparkCliSettings(
        mailboxes=[
            MailboxConfig(
                name="boite1",
                email="b1@gmail.com",
                password_source="env",
                pennylane_token_source=None,  # opt-out
            ),
            MailboxConfig(
                name="boite2",
                email="b2@gmail.com",
                password_source="env",
                pennylane_token_source="env",  # opt-in
            ),
        ],
        output=OutputConfig(root=tmp_path),
        pennylane=PennylaneConfig(),
    )
    other = [
        DoctorCheck(name="Himalaya binary", status="pass", detail="v"),
        DoctorCheck(name="Himalaya config", status="skip", detail=""),
        DoctorCheck(name="Ollama running", status="fail", detail=""),
        DoctorCheck(name="Ollama model", status="skip", detail="text"),
        DoctorCheck(name="Ollama model", status="skip", detail="vision"),
        DoctorCheck(name="IMAP boite1", status="pass", detail="ok"),
        DoctorCheck(name="IMAP boite2", status="pass", detail="ok"),
    ]
    pennylane_check = DoctorCheck(name="Pennylane boite2", status="pass", detail="ok")
    with (
        patch("necmesmailer.doctor.check_himalaya_version", return_value=other[0]),
        patch("necmesmailer.doctor.check_himalaya_config", return_value=other[1]),
        patch("necmesmailer.doctor.check_ollama_running", return_value=(other[2], None)),
        patch(
            "necmesmailer.doctor.check_ollama_model",
            side_effect=[other[3], other[4]],
        ),
        patch(
            "necmesmailer.doctor.check_imap_tls",
            side_effect=[other[5], other[6]],
        ),
        patch("necmesmailer.doctor.check_pennylane", return_value=pennylane_check),
    ):
        results = run_all_checks(settings)
    pennylane_checks = [r for r in results if "Pennylane" in r.name]
    assert len(pennylane_checks) == 1
    assert pennylane_checks[0].name == "Pennylane boite2"


def test_run_all_checks_no_pennylane_section_when_no_mailbox_configured(
    tmp_path,
):
    """All mailboxes opt-out → run_all_checks emits ZERO Pennylane DoctorChecks (D-12)."""
    from necmesmailer.config import (
        MailboxConfig,
        OutputConfig,
        PennylaneConfig,
        SparkCliSettings,
    )
    from necmesmailer.doctor import run_all_checks

    settings = SparkCliSettings(
        mailboxes=[
            MailboxConfig(
                name="b1",
                email="b1@gmail.com",
                password_source="env",
                pennylane_token_source=None,
            ),
            MailboxConfig(
                name="b2",
                email="b2@gmail.com",
                password_source="env",
                pennylane_token_source=None,
            ),
        ],
        output=OutputConfig(root=tmp_path),
        pennylane=PennylaneConfig(),
    )
    other = [
        DoctorCheck(name="Himalaya binary", status="pass", detail="v"),
        DoctorCheck(name="Himalaya config", status="skip", detail=""),
        DoctorCheck(name="Ollama running", status="fail", detail=""),
        DoctorCheck(name="Ollama model", status="skip", detail="t"),
        DoctorCheck(name="Ollama model", status="skip", detail="v"),
        DoctorCheck(name="IMAP b1", status="pass", detail="ok"),
        DoctorCheck(name="IMAP b2", status="pass", detail="ok"),
    ]
    with (
        patch("necmesmailer.doctor.check_himalaya_version", return_value=other[0]),
        patch("necmesmailer.doctor.check_himalaya_config", return_value=other[1]),
        patch("necmesmailer.doctor.check_ollama_running", return_value=(other[2], None)),
        patch(
            "necmesmailer.doctor.check_ollama_model",
            side_effect=[other[3], other[4]],
        ),
        patch(
            "necmesmailer.doctor.check_imap_tls",
            side_effect=[other[5], other[6]],
        ),
    ):
        results = run_all_checks(settings)
    pennylane_checks = [r for r in results if "Pennylane" in r.name]
    assert len(pennylane_checks) == 0

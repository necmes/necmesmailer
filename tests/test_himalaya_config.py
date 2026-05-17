"""Unit tests for necmesmailer.himalaya_config — Himalaya config renderer."""

from __future__ import annotations

from pathlib import Path

from necmesmailer.config import MailboxConfig, load_settings
from necmesmailer.himalaya_config import _render_account, render_himalaya_config, write_himalaya_config

FIXTURE = Path("tests/fixtures/sample_config.toml")
EXPECTED = Path("tests/fixtures/sample_himalaya_expected.toml")


def test_renders_match_fixture():
    settings = load_settings(FIXTURE)
    rendered = render_himalaya_config(settings)
    expected = EXPECTED.read_text(encoding="utf-8")
    assert rendered == expected, (
        f"\n--- rendered ---\n{rendered}\n--- expected ---\n{expected}"
    )


def test_write_creates_file_with_restricted_perms(tmp_path):
    settings = load_settings(FIXTURE)
    target = tmp_path / "himalaya.toml"
    result = write_himalaya_config(settings, path=target)
    assert result == target
    assert target.exists()
    # 0o600 = read+write owner only (T-02-03)
    mode = target.stat().st_mode & 0o777
    assert mode == 0o600, f"expected 0o600, got {oct(mode)}"


def test_keyring_account_uses_security_cmd():
    mb = MailboxConfig(name="boite1", email="x@gmail.com", password_source="keyring")
    out = _render_account(mb)
    assert (
        'backend.auth.cmd = "security find-generic-password -a x@gmail.com -s necmesmailer-boite1 -w"'
        in out
    )


def test_env_account_uses_printenv_cmd():
    mb = MailboxConfig(name="boite2", email="y@gmail.com", password_source="env")
    out = _render_account(mb)
    assert 'backend.auth.cmd = "printenv NECMESMAILER_BOITE2_APP_PASSWORD"' in out


def test_encryption_uses_dot_notation_1x_format():
    mb = MailboxConfig(name="x", email="x@gmail.com")
    out = _render_account(mb)
    # Pitfall 1 from RESEARCH.md — must be dot-notation, not flat string
    assert 'backend.encryption.type = "tls"' in out
    assert 'backend.encryption = "tls"' not in out  # pre-1.0 form must not appear

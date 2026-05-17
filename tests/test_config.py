"""Unit tests for necmesmailer.config — Pydantic settings layer."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from necmesmailer.config import (
    ConfigError,
    MailboxConfig,
    PennylaneConfig,
    get_mailbox_password,
    get_mailbox_pennylane_token,
    load_settings,
)

FIXTURE = Path("tests/fixtures/sample_config.toml")


def test_loads_sample_config_with_two_mailboxes():
    settings = load_settings(FIXTURE)
    assert len(settings.mailboxes) == 2
    assert settings.mailboxes[0].name == "boite1"
    assert settings.mailboxes[1].password_source == "env"
    assert settings.llm.backend == "ollama"
    assert settings.llm.ollama_text_model == "qwen2.5:7b"
    assert settings.llm.ollama_vision_model == "qwen2.5vl:7b"


def test_missing_required_mailboxes_field_raises_config_error(tmp_path):
    bad_toml = tmp_path / "no_mailboxes.toml"
    bad_toml.write_text('[llm]\nbackend = "ollama"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(bad_toml)


def test_invalid_llm_backend_value_raises_config_error(tmp_path):
    bad_toml = tmp_path / "bad_backend.toml"
    bad_toml.write_text(
        '[[mailboxes]]\nname = "x"\nemail = "x@gmail.com"\n[llm]\nbackend = "openai"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_settings(bad_toml)


def test_path_fields_expanduser():
    settings = load_settings(FIXTURE)
    assert settings.state_db_path == Path.home() / ".necmesmailer" / "state.db"
    assert settings.output.root == Path.home() / "Downloads"


def test_env_var_overrides_llm_backend(monkeypatch):
    monkeypatch.setenv("NECMESMAILER_LLM__BACKEND", "claude")
    settings = load_settings(FIXTURE)
    assert settings.llm.backend == "claude"


def test_get_mailbox_password_via_env(monkeypatch):
    monkeypatch.setenv("NECMESMAILER_BOITE2_APP_PASSWORD", "secret123")
    mailbox = MailboxConfig(name="boite2", email="bob@gmail.com", password_source="env")
    assert get_mailbox_password(mailbox) == "secret123"


def test_get_mailbox_password_via_keyring_mocked(monkeypatch):
    with patch("keyring.get_password", return_value="keychain-pwd") as mock_kp:
        mailbox = MailboxConfig(
            name="boite1", email="alice@gmail.com", password_source="keyring"
        )
        result = get_mailbox_password(mailbox)
    assert result == "keychain-pwd"
    mock_kp.assert_called_once_with("necmesmailer", "mailbox:boite1:app-password")


def test_secrets_never_appear_in_settings_repr(monkeypatch):
    """Passwords are never fields of SparkCliSettings; repr is safe by construction."""
    monkeypatch.setenv("NECMESMAILER_BOITE1_APP_PASSWORD", "topsecret")
    settings = load_settings(FIXTURE)
    assert "topsecret" not in repr(settings)


def test_missing_config_file_raises_config_error():
    with pytest.raises(ConfigError, match="config file not found"):
        load_settings(Path("/nonexistent/path/config.toml"))


# ---------------------------------------------------------------------------
# Phase 5 Plan 05-01 — pennylane_token_source field + PennylaneConfig + token resolver
# ---------------------------------------------------------------------------


def test_mailbox_config_accepts_pennylane_token_source_env():
    mailbox = MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source="env",
    )
    assert mailbox.pennylane_token_source == "env"


def test_mailbox_config_accepts_pennylane_token_source_keyring():
    mailbox = MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source="keyring",
    )
    assert mailbox.pennylane_token_source == "keyring"


def test_mailbox_config_pennylane_token_source_defaults_to_none():
    mailbox = MailboxConfig(
        name="boite1", email="alice@gmail.com", password_source="env"
    )
    assert mailbox.pennylane_token_source is None


def test_mailbox_config_rejects_invalid_pennylane_token_source():
    import pydantic

    with pytest.raises(pydantic.ValidationError) as exc_info:
        MailboxConfig(
            name="boite1",
            email="alice@gmail.com",
            password_source="env",
            pennylane_token_source="invalid",  # type: ignore[arg-type]
        )
    msg = str(exc_info.value)
    assert "env" in msg or "keyring" in msg


def test_settings_pennylane_default_section_present():
    settings = load_settings(FIXTURE)
    assert isinstance(settings.pennylane, PennylaneConfig)
    assert settings.pennylane.base_url == "https://app.pennylane.com/api/external/v2"


def test_settings_pennylane_default_bulk_workers_is_four():
    """D-20: PUSH_WORKERS default = 4 (conservative under 25 req / 5s rate-limit window)."""
    settings = load_settings(FIXTURE)
    assert settings.pennylane.bulk_push_workers == 4


def test_settings_pennylane_base_url_overridable_via_toml(tmp_path):
    cfg = tmp_path / "with_pennylane.toml"
    cfg.write_text(
        "[[mailboxes]]\n"
        'name = "boite1"\n'
        'email = "alice@gmail.com"\n'
        "\n"
        "[pennylane]\n"
        'base_url = "https://other.example/v2"\n',
        encoding="utf-8",
    )
    settings = load_settings(cfg)
    assert settings.pennylane.base_url == "https://other.example/v2"


def test_get_mailbox_pennylane_token_via_env(monkeypatch):
    monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", "tk-from-env")
    mailbox = MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source="env",
    )
    assert get_mailbox_pennylane_token(mailbox) == "tk-from-env"


def test_get_mailbox_pennylane_token_via_keyring_mocked(monkeypatch):
    with patch(
        "necmesmailer.config.keyring.get_password", return_value="tk-from-keyring"
    ) as mock_kp:
        mailbox = MailboxConfig(
            name="boite1",
            email="alice@gmail.com",
            password_source="env",
            pennylane_token_source="keyring",
        )
        result = get_mailbox_pennylane_token(mailbox)
    assert result == "tk-from-keyring"
    mock_kp.assert_called_once_with("necmesmailer", "pennylane:boite1:api-token")


def test_get_mailbox_pennylane_token_returns_none_when_unset_env(monkeypatch):
    monkeypatch.delenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", raising=False)
    mailbox = MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source="env",
    )
    assert get_mailbox_pennylane_token(mailbox) is None


def test_get_mailbox_pennylane_token_returns_none_when_token_source_none(monkeypatch):
    """Defensive: never consult env or keyring when the mailbox is not opted in."""
    # Set the env var anyway — function must NOT return it.
    monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", "tk-should-not-be-read")
    mailbox = MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source=None,
    )
    assert get_mailbox_pennylane_token(mailbox) is None


def test_pennylane_token_never_appears_in_settings_repr(monkeypatch):
    """Tokens are not Pydantic fields; repr is safe by construction (T-05-01-01)."""
    monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", "tk-leaky-token-9999")
    settings = load_settings(FIXTURE)
    assert "tk-leaky-token-9999" not in repr(settings)

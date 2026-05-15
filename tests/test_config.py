"""Unit tests for sparkcli.config — Pydantic settings layer."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from sparkcli.config import (
    ConfigError,
    MailboxConfig,
    SparkCliSettings,
    get_mailbox_password,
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
    bad_toml.write_text("[llm]\nbackend = \"ollama\"\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(bad_toml)


def test_invalid_llm_backend_value_raises_config_error(tmp_path):
    bad_toml = tmp_path / "bad_backend.toml"
    bad_toml.write_text(
        "[[mailboxes]]\nname = \"x\"\nemail = \"x@gmail.com\"\n"
        "[llm]\nbackend = \"openai\"\n",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_settings(bad_toml)


def test_path_fields_expanduser():
    settings = load_settings(FIXTURE)
    assert settings.state_db_path == Path.home() / ".sparkcli" / "state.db"
    assert settings.output.root == Path.home() / "Downloads"


def test_env_var_overrides_llm_backend(monkeypatch):
    monkeypatch.setenv("SPARKCLI_LLM__BACKEND", "claude")
    settings = load_settings(FIXTURE)
    assert settings.llm.backend == "claude"


def test_get_mailbox_password_via_env(monkeypatch):
    monkeypatch.setenv("SPARKCLI_BOITE2_APP_PASSWORD", "secret123")
    mailbox = MailboxConfig(name="boite2", email="bob@gmail.com", password_source="env")
    assert get_mailbox_password(mailbox) == "secret123"


def test_get_mailbox_password_via_keyring_mocked(monkeypatch):
    with patch("keyring.get_password", return_value="keychain-pwd") as mock_kp:
        mailbox = MailboxConfig(
            name="boite1", email="alice@gmail.com", password_source="keyring"
        )
        result = get_mailbox_password(mailbox)
    assert result == "keychain-pwd"
    mock_kp.assert_called_once_with("sparkcli", "mailbox:boite1:app-password")


def test_secrets_never_appear_in_settings_repr(monkeypatch):
    """Passwords are never fields of SparkCliSettings; repr is safe by construction."""
    monkeypatch.setenv("SPARKCLI_BOITE1_APP_PASSWORD", "topsecret")
    settings = load_settings(FIXTURE)
    assert "topsecret" not in repr(settings)


def test_missing_config_file_raises_config_error():
    with pytest.raises(ConfigError, match="config file not found"):
        load_settings(Path("/nonexistent/path/config.toml"))

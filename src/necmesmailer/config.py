"""necmesmailer configuration layer — Pydantic settings with TOML primary source + env override."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import keyring
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)


class ConfigError(Exception):
    """Raised when config.toml is missing, malformed, or fails validation.

    Caller maps to exit code 2.
    """


class MailboxConfig(BaseModel):
    """Configuration for a single Gmail mailbox."""

    name: str
    email: str
    auth_type: Literal["app-password"] = "app-password"
    password_source: Literal["env", "keyring"] = "env"
    imap_host: str = "imap.gmail.com"
    imap_port: int = 993
    gmail_archive_folder: str = Field(
        default="[Gmail]/All Mail",
        description=(
            "IMAP archive folder. Locale-dependent: '[Gmail]/Tous les messages' for French Gmail."
        ),
    )
    # Phase 5 / CFG-06: per-mailbox sink opt-in. Token itself stored in env or keyring
    # per D-10 (never in TOML). None = Pennylane disabled for this mailbox.
    pennylane_token_source: Literal["env", "keyring"] | None = None


class LLMConfig(BaseModel):
    """LLM backend configuration."""

    backend: Literal["ollama", "claude"] = "ollama"
    # Vision model — used when PDF has no text layer (image-only / scanned).
    ollama_vision_model: str = "qwen2.5vl:7b"
    # Text model — used when PDF has a text layer (fast path, no image rendering).
    ollama_text_model: str = "qwen2.5:7b"
    ollama_host: str = "http://localhost:11434"
    claude_model: str = "claude-haiku-4-5"
    claude_api_key: SecretStr | None = None  # populated from env ANTHROPIC_API_KEY


class PennylaneConfig(BaseModel):
    """Pennylane API client configuration (CFG-07).

    Phase 5 / D-17: sandbox and production share the same base URL — only credentials
    differ (verified empirically by Wave-0 spike 2026-05-17 against the real sandbox).
    """

    model_config = ConfigDict(extra="forbid")
    base_url: str = "https://app.pennylane.com/api/external/v2"
    # D-20: conservative pool size under the observed 25 req / 5s rate limit
    # (Wave-0 spike confirmed `ratelimit-limit: 25` on every response).
    bulk_push_workers: int = 4
    # Phase 5 / Plan 05-02 default: invoice `deadline` is computed as
    # `metadata.invoice_date + default_payment_terms_days` since sparkCli's
    # LLM does not currently extract payment terms. Matches the French B2B
    # Net30 convention. SPIKE-PAYLOAD-NOTES.md "Decision for Plan 05-02".
    default_payment_terms_days: int = 30


class OutputConfig(BaseModel):
    """Output directory configuration."""

    root: Path = Path("~/Downloads").expanduser()
    subdir_template: str = "{mailbox_name}/{year}"

    @field_validator("root", mode="before")
    @classmethod
    def expand_root(cls, v: object) -> Path:
        return Path(str(v)).expanduser()


class TriageConfig(BaseModel):
    """Settings for the interactive triage TUI."""

    # Number of email rows visible in the triage menu (auto-scrolls beyond).
    viewport_rows: int = 20


class SparkCliSettings(BaseSettings):
    """Top-level necmesmailer settings loaded from TOML + env vars."""

    mailboxes: list[MailboxConfig]  # REQUIRED — no default
    llm: LLMConfig = LLMConfig()
    pennylane: PennylaneConfig = PennylaneConfig()
    output: OutputConfig = OutputConfig()
    triage: TriageConfig = TriageConfig()
    state_db_path: Path = Path("~/.necmesmailer/state.db").expanduser()
    himalaya_config_path: Path = Path("~/.config/necmesmailer/himalaya.toml").expanduser()

    model_config = SettingsConfigDict(
        env_prefix="NECMESMAILER_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
    )

    @field_validator("state_db_path", "himalaya_config_path", mode="before")
    @classmethod
    def expand_path(cls, v: object) -> Path:
        return Path(str(v)).expanduser()

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # env vars override TOML — secrets can come via env (CFG-02)
        # This method receives a fixed toml_file path; see load_settings for path logic.
        # The TomlConfigSettingsSource is injected via _build_settings_cls in load_settings.
        return (init_settings, env_settings, dotenv_settings)


def load_settings(config_path: Path | None = None) -> SparkCliSettings:
    """Load from config.toml (path resolved per priority) + env vars.

    Path resolution order:
    1. ``config_path`` argument if provided
    2. ``NECMESMAILER_CONFIG_PATH`` env var if set
    3. Default: ``~/.config/necmesmailer/config.toml``

    Raises:
        ConfigError: if the file is missing, malformed TOML, or fails Pydantic validation.
    """
    if config_path is not None:
        resolved = Path(config_path).expanduser()
    elif env_path := os.environ.get("NECMESMAILER_CONFIG_PATH"):
        resolved = Path(env_path).expanduser()
    else:
        resolved = Path("~/.config/necmesmailer/config.toml").expanduser()

    # Validate file existence before letting pydantic-settings silently produce defaults
    if not resolved.exists():
        raise ConfigError(
            f"config file not found: {resolved}\n"
            "Create one at that path or point to a custom path via --config or NECMESMAILER_CONFIG_PATH."
        )

    try:
        # Build a dynamic subclass that injects the correct toml_file path
        class _DynamicSettings(SparkCliSettings):
            @classmethod
            def settings_customise_sources(
                cls,
                settings_cls: type[BaseSettings],
                init_settings: PydanticBaseSettingsSource,
                env_settings: PydanticBaseSettingsSource,
                dotenv_settings: PydanticBaseSettingsSource,
                file_secret_settings: PydanticBaseSettingsSource,
            ) -> tuple[PydanticBaseSettingsSource, ...]:
                return (
                    init_settings,
                    env_settings,
                    dotenv_settings,
                    TomlConfigSettingsSource(settings_cls, toml_file=resolved),
                )

        return _DynamicSettings()  # type: ignore[return-value]

    except Exception as exc:
        # Catch pydantic ValidationError, TOMLDecodeError, and any other parse failure
        raise ConfigError(f"failed to load config from {resolved}: {exc}") from exc


def get_mailbox_password(mailbox: MailboxConfig) -> str | None:
    """Resolve the App Password for a mailbox.

    Never logs or includes the password in any __repr__ or string format.

    Returns:
        The password string, or None if not found/unset.
    """
    if mailbox.password_source == "keyring":
        return keyring.get_password("necmesmailer", f"mailbox:{mailbox.name}:app-password")
    # env path
    env_var = f"NECMESMAILER_{mailbox.name.upper()}_APP_PASSWORD"
    return os.environ.get(env_var)


def get_mailbox_pennylane_token(mailbox: MailboxConfig) -> str | None:
    """Resolve the Pennylane API token for a mailbox without ever logging it (T-05-01-01).

    Returns None when:
      - ``pennylane_token_source`` is None (mailbox is not Pennylane-enabled), OR
      - source is set but env var / keyring entry is missing.

    Token storage backends per D-10:
      env:     ``NECMESMAILER_<NAME_UPPER>_PENNYLANE_TOKEN``
      keyring: service=``necmesmailer``, account=``pennylane:<mailbox.name>:api-token``
    """
    if mailbox.pennylane_token_source is None:
        return None
    if mailbox.pennylane_token_source == "keyring":
        return keyring.get_password("necmesmailer", f"pennylane:{mailbox.name}:api-token")
    env_var = f"NECMESMAILER_{mailbox.name.upper()}_PENNYLANE_TOKEN"
    return os.environ.get(env_var)

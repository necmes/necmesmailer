"""Tests for necmesmailer init + add commands (Phase 5.1 — UX setup helpers).

RED phase: all tests will fail until src/necmesmailer/setup.py + cli.py wiring are implemented.
"""

from __future__ import annotations

import json
import stat
import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from necmesmailer.cli import app

runner = CliRunner()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config_with_mailbox(tmp_path: Path) -> Path:
    """Write a minimal valid config.toml that already has one mailbox."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "# necmesmailer config — managed by `necmesmailer init` / `necmesmailer add`\n"
        "\n"
        "[[mailboxes]]\n"
        'name = "existing"\n'
        'email = "existing@gmail.com"\n'
        'auth_type = "app-password"\n'
        'password_source = "keyring"\n'
        'imap_host = "imap.gmail.com"\n'
        "imap_port = 993\n"
        'gmail_archive_folder = "[Gmail]/All Mail"\n'
        "\n"
        "[llm]\n"
        'backend = "ollama"\n'
        'ollama_text_model = "qwen2.5:7b"\n'
        'ollama_vision_model = "qwen2.5vl:7b"\n'
        'ollama_host = "http://localhost:11434"\n'
        'claude_model = "claude-haiku-4-5"\n'
        "\n"
        "[output]\n"
        'root = "~/Downloads"\n'
        'subdir_template = "{mailbox_name}/{year}"\n'
        "\n"
        f'state_db_path = "{tmp_path / "state.db"}"\n'
        f'himalaya_config_path = "{tmp_path / "himalaya.toml"}"\n',
        encoding="utf-8",
    )
    return cfg


# ---------------------------------------------------------------------------
# necmesmailer init — filesystem creation tests
# ---------------------------------------------------------------------------


def test_init_creates_config_file_at_default_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """init creates config.toml at ~/.config/necmesmailer/config.toml (via HOME monkeypatch)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    expected = tmp_path / ".config" / "necmesmailer" / "config.toml"
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    assert expected.exists(), f"Config file not created: {expected}"


def test_init_creates_parent_dir_if_missing(tmp_path: Path) -> None:
    """init creates ~/.config/necmesmailer/ if it doesn't exist."""
    cfg_path = tmp_path / "subdir" / "config.toml"
    result = runner.invoke(app, ["init", "--config", str(cfg_path)])
    assert result.exit_code == 0, result.output
    assert cfg_path.parent.is_dir()
    assert cfg_path.exists()


def test_init_creates_state_db_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """init creates ~/.necmesmailer/ for state.db."""
    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    state_dir = tmp_path / ".necmesmailer"
    assert state_dir.is_dir()


def test_init_refuses_overwrite_without_force(tmp_path: Path) -> None:
    """init exits 2 with clear message when config already exists and --force not set."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("existing = true\n", encoding="utf-8")
    result = runner.invoke(app, ["init", "--config", str(cfg_path)])
    assert result.exit_code == 2, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "already exists" in combined
    assert "--force" in combined
    # File must be unchanged
    assert cfg_path.read_text() == "existing = true\n"


def test_init_force_overwrites_existing(tmp_path: Path) -> None:
    """init --force overwrites an existing config file."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("existing = true\n", encoding="utf-8")
    result = runner.invoke(app, ["init", "--config", str(cfg_path), "--force"])
    assert result.exit_code == 0, result.output
    content = cfg_path.read_text(encoding="utf-8")
    assert "existing = true" not in content
    assert "mailboxes" in content


def test_init_writes_valid_toml_loadable_by_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """init writes a TOML file that can be parsed (even with empty mailboxes)."""
    cfg_path = tmp_path / "config.toml"
    result = runner.invoke(app, ["init", "--config", str(cfg_path)])
    assert result.exit_code == 0, result.output
    # Should parse as valid TOML
    content = cfg_path.read_text(encoding="utf-8")
    parsed = tomllib.loads(content)
    # Must have known sections
    assert "llm" in parsed
    assert "output" in parsed
    assert "state_db_path" in parsed
    assert "himalaya_config_path" in parsed


# ---------------------------------------------------------------------------
# necmesmailer add — error path tests (no config, validation)
# ---------------------------------------------------------------------------


def test_add_fails_when_no_config_exists(tmp_path: Path) -> None:
    """add exits 2 with a helpful message when no config.toml exists."""
    missing = tmp_path / "nonexistent.toml"
    result = runner.invoke(app, ["add", "--config", str(missing)])
    assert result.exit_code == 2, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "init" in combined.lower()


def test_add_validates_name_regex(tmp_path: Path) -> None:
    """add rejects names that fail [a-z0-9_-]+ validation."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    # Invalid name: uppercase + spaces
    result = runner.invoke(
        app,
        [
            "add",
            "--config",
            str(cfg),
            "--name",
            "Boite 1",
            "--email",
            "test@gmail.com",
            "--password",
            "abcdefghijklmnop",
            "--source",
            "env",
        ],
    )
    assert result.exit_code != 0, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "invalid" in combined.lower() or "name" in combined.lower()

    # Valid name: should proceed further (may fail on other grounds but not name)
    result_valid = runner.invoke(
        app,
        [
            "add",
            "--config",
            str(cfg),
            "--name",
            "boite1",
            "--email",
            "test@gmail.com",
            "--password",
            "abcdefghijklmnop",
            "--source",
            "env",
        ],
    )
    # Should not fail on name validation (may succeed or fail on other grounds)
    combined_valid = (result_valid.stdout or "") + (result_valid.stderr or "")
    assert "invalid name" not in combined_valid.lower()


def test_add_validates_password_length_16_after_strip_spaces(tmp_path: Path) -> None:
    """add rejects passwords that are not 16 chars after stripping spaces."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    # Too short: 15 chars
    result = runner.invoke(
        app,
        [
            "add",
            "--config",
            str(cfg),
            "--name",
            "boite1",
            "--email",
            "test@gmail.com",
            "--password",
            "abcdefghijklmno",  # 15 chars
            "--source",
            "env",
        ],
    )
    assert result.exit_code != 0, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "password" in combined.lower() or "16" in combined

    # Exactly 16 with spaces (Google style "xxxx xxxx xxxx xxxx") should be accepted
    result_spaced = runner.invoke(
        app,
        [
            "add",
            "--config",
            str(cfg),
            "--name",
            "boite1",
            "--email",
            "test@gmail.com",
            "--password",
            "abcd efgh ijkl mnop",  # 16 chars + spaces → stripped = 16
            "--source",
            "env",
        ],
    )
    # Should NOT fail on password length (may succeed or fail for other reasons)
    combined_spaced = (result_spaced.stdout or "") + (result_spaced.stderr or "")
    assert "16" not in combined_spaced or "password" not in combined_spaced.lower()


def test_add_duplicate_name_routes_to_pennylane_attach_prompt(tmp_path: Path) -> None:
    """Phase 5 D-09: duplicate-name no longer raises — routes to Pennylane attach prompt.

    Previously raised ``ValueError("Mailbox 'X' already exists.")``. Now the
    Gmail block is skipped and the user is offered the Pennylane attach flow.
    """
    cfg = _make_config_with_mailbox(tmp_path)

    # Decline the Pennylane prompt with 'n' so the test asserts the routing only.
    result = runner.invoke(
        app,
        [
            "add",
            "--config",
            str(cfg),
            "--name",
            "existing",
            "--email",
            "other@gmail.com",
            "--password",
            "abcdefghijklmnop",
            "--source",
            "env",
        ],
        input="n\n",
    )
    # New behavior: routed to Pennylane attach (exit 0, prompt visible).
    assert result.exit_code == 0, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "existing" in combined
    assert "Pennylane" in combined or "pennylane" in combined


# ---------------------------------------------------------------------------
# necmesmailer add — keyring + env secret storage tests
# ---------------------------------------------------------------------------


def test_add_keyring_invokes_security_with_correct_argv(tmp_path: Path) -> None:
    """add --source keyring calls security add-generic-password with exact list argv."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "keyring",
            ],
            input="n\n",  # decline post-Gmail Pennylane prompt (D-08)
        )
    assert result.exit_code == 0, result.output

    # Verify subprocess.run was called with the expected `security` argv (list,
    # no shell=True). After the security call, `add_mailbox` also probes Himalaya
    # via subprocess.run to auto-detect the locale-correct Gmail archive folder,
    # so we filter the call list rather than asserting a single call.
    expected_security_cmd = [
        "security",
        "add-generic-password",
        "-s",
        "necmesmailer-boite1",
        "-a",
        "alice@gmail.com",
        "-w",
        "abcdefghijklmnop",
        "-U",
    ]
    security_calls = [
        c
        for c in mock_run.call_args_list
        if (c.args[0] if c.args else c.kwargs.get("args")) == expected_security_cmd
    ]
    assert len(security_calls) == 1, (
        f"Expected exactly one security call, got: {mock_run.call_args_list}"
    )
    # shell=True must never be used on ANY subprocess.run call
    for c in mock_run.call_args_list:
        assert c.kwargs.get("shell", False) is False


def test_add_env_appends_to_env_file_with_chmod_600(tmp_path: Path) -> None:
    """add --source env creates/appends to .env and sets chmod 600."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    # Patch himalaya config write to avoid needing full settings roundtrip
    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="n\n",  # decline post-Gmail Pennylane prompt (D-08)
        )
    assert result.exit_code == 0, result.output

    env_file = cfg.parent / ".env"
    assert env_file.exists()
    content = env_file.read_text(encoding="utf-8")
    assert "NECMESMAILER_BOITE1_APP_PASSWORD=abcdefghijklmnop" in content

    # Permissions: owner read+write only (0o600)
    mode = stat.S_IMODE(env_file.stat().st_mode)
    assert mode == 0o600, f"Expected 0o600, got {oct(mode)}"


# ---------------------------------------------------------------------------
# necmesmailer add — TOML append + round-trip tests
# ---------------------------------------------------------------------------


def test_add_appends_mailbox_block_to_toml(tmp_path: Path) -> None:
    """add appends a [[mailboxes]] block that survives a tomllib.loads round-trip."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="n\n",  # decline post-Gmail Pennylane prompt (D-08)
        )
    assert result.exit_code == 0, result.output

    content = cfg.read_text(encoding="utf-8")
    parsed = tomllib.loads(content)
    assert len(parsed["mailboxes"]) == 1
    mb = parsed["mailboxes"][0]
    assert mb["name"] == "boite1"
    assert mb["email"] == "alice@gmail.com"
    assert mb["auth_type"] == "app-password"
    assert mb["password_source"] == "env"
    assert mb["imap_host"] == "imap.gmail.com"
    assert mb["imap_port"] == 993


def test_add_french_locale_sets_archive_folder_tous_les_messages(
    tmp_path: Path,
) -> None:
    """add --french-locale sets gmail_archive_folder to '[Gmail]/Tous les messages'."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("necmesmailer.setup.write_himalaya_config"), patch(
        "necmesmailer.setup._detect_gmail_archive_folder",
        return_value=None,  # detector fails → placeholder kept (set by --french-locale)
    ):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
                "--french-locale",
            ],
            input="n\n",  # decline post-Gmail Pennylane prompt (D-08)
        )
    assert result.exit_code == 0, result.output

    content = cfg.read_text(encoding="utf-8")
    parsed = tomllib.loads(content)
    mb = parsed["mailboxes"][0]
    assert mb["gmail_archive_folder"] == "[Gmail]/Tous les messages"


def test_add_auto_detects_fr_archive_folder_via_himalaya(tmp_path: Path) -> None:
    """add auto-detects '[Gmail]/Tous les messages' from himalaya folder list JSON.

    Mock `_detect_gmail_archive_folder` to simulate a French Gmail account: the
    `\\All`-flagged folder is `[Gmail]/Tous les messages`. Even without
    `--french-locale`, the TOML should land on the FR name.
    """
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("necmesmailer.setup.write_himalaya_config"), patch(
        "necmesmailer.setup._detect_gmail_archive_folder",
        return_value="[Gmail]/Tous les messages",
    ):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
                # NO --french-locale flag — relying on auto-detect
            ],
            input="n\n",
        )
    assert result.exit_code == 0, result.output

    content = cfg.read_text(encoding="utf-8")
    parsed = tomllib.loads(content)
    mb = parsed["mailboxes"][0]
    assert mb["gmail_archive_folder"] == "[Gmail]/Tous les messages"


def test_add_auto_detect_fallback_when_probe_fails(tmp_path: Path) -> None:
    """When himalaya probe returns None, the default '[Gmail]/All Mail' is kept."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("necmesmailer.setup.write_himalaya_config"), patch(
        "necmesmailer.setup._detect_gmail_archive_folder", return_value=None
    ):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="n\n",
        )
    assert result.exit_code == 0, result.output

    content = cfg.read_text(encoding="utf-8")
    parsed = tomllib.loads(content)
    mb = parsed["mailboxes"][0]
    assert mb["gmail_archive_folder"] == "[Gmail]/All Mail"


def test_detect_gmail_archive_folder_parses_himalaya_json(tmp_path: Path) -> None:
    """_detect_gmail_archive_folder finds the `\\All`-flagged folder in JSON output."""
    from necmesmailer.setup import _detect_gmail_archive_folder

    himalaya_cfg = tmp_path / "himalaya.toml"
    himalaya_cfg.write_text("# placeholder\n", encoding="utf-8")

    # Simulate Himalaya 1.x JSON shape: list of {name, desc}
    fake_output = json.dumps(
        [
            {"name": "INBOX", "desc": "\\HasNoChildren"},
            {"name": "[Gmail]/Tous les messages", "desc": "\\All, \\HasNoChildren"},
            {"name": "[Gmail]/Brouillons", "desc": "\\Drafts, \\HasNoChildren"},
        ]
    )
    with patch("necmesmailer.setup.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0, stdout=fake_output, stderr=""
        )
        result = _detect_gmail_archive_folder(himalaya_cfg, "perso")

    assert result == "[Gmail]/Tous les messages"
    # Verify subprocess argv shape (no shell=True, list argv, stdin DEVNULL)
    call = mock_run.call_args
    cmd = call.args[0]
    assert cmd[0] == "himalaya"
    assert "--config" in cmd and "folder" in cmd and "list" in cmd
    assert "-a" in cmd and "perso" in cmd
    assert "--output" in cmd and "json" in cmd
    assert call.kwargs.get("shell", False) is False


def test_detect_gmail_archive_folder_returns_none_on_subprocess_error(
    tmp_path: Path,
) -> None:
    """_detect_gmail_archive_folder returns None when himalaya is unreachable."""
    from necmesmailer.setup import _detect_gmail_archive_folder

    himalaya_cfg = tmp_path / "himalaya.toml"
    himalaya_cfg.write_text("# placeholder\n", encoding="utf-8")

    with patch("necmesmailer.setup.subprocess.run") as mock_run:
        mock_run.side_effect = FileNotFoundError("himalaya not installed")
        assert _detect_gmail_archive_folder(himalaya_cfg, "perso") is None

    with patch("necmesmailer.setup.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="boom")
        assert _detect_gmail_archive_folder(himalaya_cfg, "perso") is None

    with patch("necmesmailer.setup.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stdout="not json", stderr="")
        assert _detect_gmail_archive_folder(himalaya_cfg, "perso") is None


def test_detect_gmail_archive_folder_returns_none_when_no_all_flag(
    tmp_path: Path,
) -> None:
    """When the JSON has no folder with `\\All`, return None (don't guess)."""
    from necmesmailer.setup import _detect_gmail_archive_folder

    himalaya_cfg = tmp_path / "himalaya.toml"
    himalaya_cfg.write_text("# placeholder\n", encoding="utf-8")

    fake_output = json.dumps(
        [
            {"name": "INBOX", "desc": "\\HasNoChildren"},
            {"name": "[Gmail]/Trash", "desc": "\\Trash, \\HasNoChildren"},
        ]
    )
    with patch("necmesmailer.setup.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(
            returncode=0, stdout=fake_output, stderr=""
        )
        assert _detect_gmail_archive_folder(himalaya_cfg, "perso") is None


# ---------------------------------------------------------------------------
# necmesmailer add — himalaya re-generation
# ---------------------------------------------------------------------------


def test_add_regenerates_himalaya_toml(tmp_path: Path) -> None:
    """add calls write_himalaya_config after appending mailbox block."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("necmesmailer.setup.write_himalaya_config") as mock_write:
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="n\n",  # decline post-Gmail Pennylane prompt (D-08)
        )
    assert result.exit_code == 0, result.output
    mock_write.assert_called_once()


# ---------------------------------------------------------------------------
# necmesmailer add — security: password must never appear in output
# ---------------------------------------------------------------------------


def test_add_never_logs_password(tmp_path: Path, capsys) -> None:
    """The password string must never appear in stdout or stderr."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])
    secret = "s3cr3tpassw0rdXX"

    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                secret,
                "--source",
                "env",
            ],
            input="n\n",  # decline post-Gmail Pennylane prompt (D-08)
        )
    combined = (result.stdout or "") + (result.stderr or "")
    assert secret not in combined, "Password must NEVER appear in terminal output"


# ---------------------------------------------------------------------------
# necmesmailer add — env var naming convention
# ---------------------------------------------------------------------------


def test_add_password_source_env_creates_dotenv_with_correct_var_name(
    tmp_path: Path,
) -> None:
    """Env var name for mailbox 'my_acct' must be NECMESMAILER_MY_ACCT_APP_PASSWORD."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "my_acct",
                "--email",
                "myacct@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="n\n",  # decline post-Gmail Pennylane prompt (D-08)
        )
    assert result.exit_code == 0, result.output
    env_file = cfg.parent / ".env"
    content = env_file.read_text(encoding="utf-8")
    assert "NECMESMAILER_MY_ACCT_APP_PASSWORD=abcdefghijklmnop" in content


# ---------------------------------------------------------------------------
# necmesmailer --help — smoke: new commands visible
# ---------------------------------------------------------------------------


def test_help_lists_init_and_add_commands() -> None:
    """--help lists both 'init' and 'add' commands."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0, result.output
    assert "init" in result.stdout
    assert "add" in result.stdout


# ---------------------------------------------------------------------------
# Phase 5 / Plan 05-02 — Pennylane prompt after new-mailbox Gmail success (D-08)
# ---------------------------------------------------------------------------


def test_add_prompts_for_pennylane_after_gmail_success_user_declines(
    tmp_path: Path,
) -> None:
    """D-08: user declines the post-Gmail Pennylane prompt → exit 0, no Pennylane state.

    No pennylane_token_source in TOML; no NECMESMAILER_*_PENNYLANE_TOKEN in .env.
    """
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="n\n",  # decline Pennylane prompt
        )
    assert result.exit_code == 0, result.output
    parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
    mb = parsed["mailboxes"][0]
    assert "pennylane_token_source" not in mb
    env_file = cfg.parent / ".env"
    content = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
    assert "PENNYLANE_TOKEN" not in content


def test_add_prompts_for_pennylane_after_gmail_success_user_accepts_env(
    tmp_path: Path,
) -> None:
    """D-08: user accepts Pennylane with env-source → TOML + .env populated, chmod 0o600 preserved."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="y\npnly-test-token-DO-NOT-LEAK\nenv\n",
        )
    assert result.exit_code == 0, result.output
    parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
    mb = parsed["mailboxes"][0]
    assert mb["pennylane_token_source"] == "env"
    env_file = cfg.parent / ".env"
    content = env_file.read_text(encoding="utf-8")
    assert "NECMESMAILER_BOITE1_PENNYLANE_TOKEN=pnly-test-token-DO-NOT-LEAK" in content
    # .env still chmod 0o600 (app password line + pennylane line)
    mode = stat.S_IMODE(env_file.stat().st_mode)
    assert mode == 0o600, f"Expected 0o600, got {oct(mode)}"


def test_add_prompts_for_pennylane_after_gmail_success_user_accepts_keyring(
    tmp_path: Path,
) -> None:
    """D-08 + D-10: user accepts Pennylane with keyring → security argv matches config.py resolver."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    recorded_calls: list = []

    def _fake_run(argv, *args, **kwargs):
        recorded_calls.append(argv)
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("necmesmailer.setup.subprocess.run", side_effect=_fake_run),
        patch("necmesmailer.setup.write_himalaya_config"),
    ):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="y\npnly-tk-keyring\nkeyring\n",
        )
    assert result.exit_code == 0, result.output
    parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
    mb = parsed["mailboxes"][0]
    assert mb["pennylane_token_source"] == "keyring"
    # The Pennylane keyring call must match config.py:
    # keyring.get_password("necmesmailer", "pennylane:boite1:api-token")
    pennylane_call = next(
        (
            argv
            for argv in recorded_calls
            if isinstance(argv, list)
            and "security" in argv
            and "pennylane:boite1:api-token" in argv
        ),
        None,
    )
    assert pennylane_call is not None, (
        f"No pennylane keyring call captured. Got: {recorded_calls}"
    )
    assert pennylane_call == [
        "security",
        "add-generic-password",
        "-s",
        "necmesmailer",
        "-a",
        "pennylane:boite1:api-token",
        "-w",
        "pnly-tk-keyring",
        "-U",
    ]


# ---------------------------------------------------------------------------
# Phase 5 / Plan 05-02 — Existing-mailbox attach-mode (D-09)
# ---------------------------------------------------------------------------


def test_add_existing_name_attaches_pennylane_without_gmail_reprompt(
    tmp_path: Path,
) -> None:
    """D-09: necmesmailer add <existing-name> skips Gmail entirely, jumps to Pennylane prompt."""
    cfg = _make_config_with_mailbox(tmp_path)

    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            ["add", "--config", str(cfg), "--name", "existing"],
            input="y\npnly-attach-tk\nenv\n",
        )
    assert result.exit_code == 0, result.output
    parsed = tomllib.loads(cfg.read_text(encoding="utf-8"))
    # Find the existing mailbox (should be only one)
    existing = next(mb for mb in parsed["mailboxes"] if mb["name"] == "existing")
    assert existing["pennylane_token_source"] == "env"
    # Original Gmail fields unchanged
    assert existing["email"] == "existing@gmail.com"
    assert existing["password_source"] == "keyring"
    # .env has the token
    env_file = cfg.parent / ".env"
    assert env_file.exists()
    content = env_file.read_text(encoding="utf-8")
    assert "NECMESMAILER_EXISTING_PENNYLANE_TOKEN=pnly-attach-tk" in content


def test_add_existing_name_skipping_pennylane_is_a_noop(tmp_path: Path) -> None:
    """D-09: user declines Pennylane → exit 0, no changes to TOML, no .env."""
    cfg = _make_config_with_mailbox(tmp_path)
    original_text = cfg.read_text(encoding="utf-8")

    result = runner.invoke(
        app,
        ["add", "--config", str(cfg), "--name", "existing"],
        input="n\n",
    )
    assert result.exit_code == 0, result.output
    # TOML unchanged
    assert cfg.read_text(encoding="utf-8") == original_text


def test_add_pennylane_existing_mailbox_preserves_other_mailboxes(
    tmp_path: Path,
) -> None:
    """D-09 + T-05-02-05: TOML rewrite must not damage neighbor mailboxes."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])
    # Add two mailboxes
    with patch("necmesmailer.setup.write_himalaya_config"):
        runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "a@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="n\n",  # decline pennylane during initial add
        )
        runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite2",
                "--email",
                "b@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="n\n",
        )
    parsed_before = tomllib.loads(cfg.read_text(encoding="utf-8"))
    boite2_before = next(
        mb for mb in parsed_before["mailboxes"] if mb["name"] == "boite2"
    )

    # Attach Pennylane to boite1 only
    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            ["add", "--config", str(cfg), "--name", "boite1"],
            input="y\npnly-only-boite1\nenv\n",
        )
    assert result.exit_code == 0, result.output

    parsed_after = tomllib.loads(cfg.read_text(encoding="utf-8"))
    boite1_after = next(
        mb for mb in parsed_after["mailboxes"] if mb["name"] == "boite1"
    )
    boite2_after = next(
        mb for mb in parsed_after["mailboxes"] if mb["name"] == "boite2"
    )
    assert boite1_after["pennylane_token_source"] == "env"
    # boite2 untouched
    assert "pennylane_token_source" not in boite2_after
    assert boite2_after == boite2_before


def test_add_pennylane_existing_mailbox_validates_name(tmp_path: Path) -> None:
    """T-05-02-05: name regex must run BEFORE TOML mutation when attaching to existing mailbox."""
    cfg = _make_config_with_mailbox(tmp_path)
    original = cfg.read_text(encoding="utf-8")

    result = runner.invoke(
        app,
        ["add", "--config", str(cfg), "--name", "../etc"],
    )
    assert result.exit_code == 2, result.output
    combined = (result.stdout or "") + (result.stderr or "")
    assert "invalid" in combined.lower() or "name" in combined.lower()
    # TOML unchanged
    assert cfg.read_text(encoding="utf-8") == original


# ---------------------------------------------------------------------------
# Phase 5 / Plan 05-02 — Token-leak regression (T-05-02-04)
# ---------------------------------------------------------------------------


def test_add_pennylane_token_never_logged_on_error(tmp_path: Path) -> None:
    """T-05-02-04: Pennylane token MUST NOT appear in stdout/stderr on any path."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])
    secret_token = "pnly-tk-NEVER-LOG-ME"

    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            # Third input is an invalid source forcing the error path
            input=f"y\n{secret_token}\nINVALID_SOURCE\n",
        )
    combined = (result.stdout or "") + (result.stderr or "")
    assert secret_token not in combined, (
        f"Pennylane token leaked to output: {combined[:500]}"
    )


def test_add_env_appends_pennylane_token_to_env_file(tmp_path: Path) -> None:
    """T-05-02-04: env var line is APPENDED (does not overwrite app-password) and chmod 0o600 preserved."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])

    with patch("necmesmailer.setup.write_himalaya_config"):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="y\npnly-tk-env\nenv\n",
        )
    assert result.exit_code == 0, result.output
    env_file = cfg.parent / ".env"
    content = env_file.read_text(encoding="utf-8")
    # Both lines present
    assert "NECMESMAILER_BOITE1_APP_PASSWORD=abcdefghijklmnop" in content
    assert "NECMESMAILER_BOITE1_PENNYLANE_TOKEN=pnly-tk-env" in content
    # chmod preserved
    mode = stat.S_IMODE(env_file.stat().st_mode)
    assert mode == 0o600, f"Expected 0o600, got {oct(mode)}"


def test_add_keyring_invokes_security_for_pennylane(tmp_path: Path) -> None:
    """D-10: pennylane keyring call uses service='necmesmailer', account='pennylane:<name>:api-token'."""
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])
    recorded_calls: list = []

    def _fake_run(argv, *args, **kwargs):
        recorded_calls.append(argv)
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("necmesmailer.setup.subprocess.run", side_effect=_fake_run),
        patch("necmesmailer.setup.write_himalaya_config"),
    ):
        result = runner.invoke(
            app,
            [
                "add",
                "--config",
                str(cfg),
                "--name",
                "boite1",
                "--email",
                "alice@gmail.com",
                "--password",
                "abcdefghijklmnop",
                "--source",
                "env",
            ],
            input="y\npnly-tk-keyring\nkeyring\n",
        )
    assert result.exit_code == 0, result.output
    pennylane_calls = [
        argv
        for argv in recorded_calls
        if isinstance(argv, list) and "pennylane:boite1:api-token" in argv
    ]
    assert len(pennylane_calls) == 1
    assert pennylane_calls[0] == [
        "security",
        "add-generic-password",
        "-s",
        "necmesmailer",
        "-a",
        "pennylane:boite1:api-token",
        "-w",
        "pnly-tk-keyring",
        "-U",
    ]

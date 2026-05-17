"""Coverage tests for necmesmailer/cli.py — interactive prompts, run command, mailboxes list.

Targets the un-covered branches:
- add: interactive name / email / password / source prompts (when flags absent)
- add: FileNotFoundError + RuntimeError catches around add_mailbox
- _run_pennylane_attach_prompt: invalid source, ValueError + RuntimeError catches
- doctor: init_db OSError → exit 2
- _pick_mailbox_interactive: digit + 'a' + invalid path branches
- run: no mailboxes / single mailbox / multi-mailbox via --mailbox / non-TTY error /
  unknown mailbox name
- mailboxes: empty / non-empty rendering
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from necmesmailer.cli import _pick_mailbox_interactive, app

runner = CliRunner()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_initialized_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "config.toml"
    runner.invoke(app, ["init", "--config", str(cfg)])
    return cfg


def _make_empty_mailboxes_config(tmp_path: Path) -> Path:
    """Valid config with explicit empty mailboxes list — for run/mailboxes empty branches."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "mailboxes = []\n"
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


def _make_config_with_mailbox(tmp_path: Path, name: str = "boite1") -> Path:
    """Write a minimal valid config.toml with one mailbox."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[[mailboxes]]\n"
        f'name = "{name}"\n'
        f'email = "{name}@gmail.com"\n'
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


def _make_config_with_two_mailboxes(tmp_path: Path) -> Path:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[[mailboxes]]\n"
        'name = "boite1"\n'
        'email = "alice@gmail.com"\n'
        'auth_type = "app-password"\n'
        'password_source = "keyring"\n'
        'imap_host = "imap.gmail.com"\n'
        "imap_port = 993\n"
        'gmail_archive_folder = "[Gmail]/All Mail"\n'
        "\n"
        "[[mailboxes]]\n"
        'name = "boite2"\n'
        'email = "bob@gmail.com"\n'
        'auth_type = "app-password"\n'
        'password_source = "env"\n'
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
# add — interactive prompts for missing flags
# ---------------------------------------------------------------------------


class TestAddInteractivePrompts:
    """When --name/--email/--password/--source are omitted, the command prompts."""

    def test_prompts_for_all_fields_when_absent(self, tmp_path: Path) -> None:
        """All four prompts execute; password loop iterates once on a valid value."""
        cfg = _make_initialized_config(tmp_path)
        with patch("necmesmailer.setup.write_himalaya_config"), patch(
            "necmesmailer.setup._detect_gmail_archive_folder",
            return_value="[Gmail]/All Mail",
        ):
            result = runner.invoke(
                app,
                ["add", "--config", str(cfg)],
                # Order: name, email, password, source (default 'keyring' accepted via empty),
                # then decline Pennylane attach prompt.
                input="boite1\nalice@gmail.com\nabcdefghijklmnop\nenv\nn\n",
            )
        assert result.exit_code == 0, result.output

    def test_password_prompt_retries_on_short_password(self, tmp_path: Path) -> None:
        """User enters a too-short password first, then the correct length."""
        cfg = _make_initialized_config(tmp_path)
        with patch("necmesmailer.setup.write_himalaya_config"), patch(
            "necmesmailer.setup._detect_gmail_archive_folder",
            return_value="[Gmail]/All Mail",
        ):
            result = runner.invoke(
                app,
                ["add", "--config", str(cfg)],
                # name, email, [bad pw], [good pw], source, pennylane=n
                input="boite1\nalice@gmail.com\nshort\nabcdefghijklmnop\nenv\nn\n",
            )
        assert result.exit_code == 0, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        # The retry message uses "16 characters"
        assert "16" in combined

    def test_name_prompt_retries_on_invalid_then_routes_existing(
        self, tmp_path: Path
    ) -> None:
        """User enters bad name, then a name that matches existing → Pennylane attach branch."""
        cfg = _make_config_with_mailbox(tmp_path, name="alreadyhere")
        result = runner.invoke(
            app,
            ["add", "--config", str(cfg)],
            # Bad uppercase, then "alreadyhere" (existing) → routes to Pennylane prompt → 'n'
            input="BAD NAME\nalreadyhere\nn\n",
        )
        assert result.exit_code == 0, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "Invalid name" in combined or "invalid" in combined.lower()
        assert "Pennylane" in combined or "pennylane" in combined

    def test_source_prompt_default_keyring(self, tmp_path: Path) -> None:
        """Empty source prompt accepts the 'keyring' default."""
        cfg = _make_initialized_config(tmp_path)
        with patch("subprocess.run") as mock_run, patch(
            "necmesmailer.setup.write_himalaya_config"
        ), patch(
            "necmesmailer.setup._detect_gmail_archive_folder",
            return_value="[Gmail]/All Mail",
        ):
            mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
            result = runner.invoke(
                app,
                ["add", "--config", str(cfg)],
                # name, email, password, [empty source -> keyring], decline pennylane
                input="boite1\nalice@gmail.com\nabcdefghijklmnop\n\nn\n",
            )
        assert result.exit_code == 0, result.output

    def test_source_via_flag_uppercase_normalized_to_keyring(
        self, tmp_path: Path
    ) -> None:
        """`--source KEYRING` (uppercase) is normalized to 'keyring' (default branch)."""
        cfg = _make_initialized_config(tmp_path)
        with patch("subprocess.run") as mock_run, patch(
            "necmesmailer.setup.write_himalaya_config"
        ), patch(
            "necmesmailer.setup._detect_gmail_archive_folder",
            return_value="[Gmail]/All Mail",
        ):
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
                    "KEYRING",  # mixed case → still keyring path
                ],
                input="n\n",
            )
        assert result.exit_code == 0, result.output


# ---------------------------------------------------------------------------
# add — error branches around add_mailbox
# ---------------------------------------------------------------------------


class TestAddMailboxErrors:
    def test_add_mailbox_value_error_exits_two(self, tmp_path: Path) -> None:
        cfg = _make_initialized_config(tmp_path)
        with patch(
            "necmesmailer.cli.add_mailbox",
            side_effect=ValueError("name reserved"),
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
            )
        assert result.exit_code == 2, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "name reserved" in combined

    def test_add_mailbox_file_not_found_exits_two(self, tmp_path: Path) -> None:
        cfg = _make_initialized_config(tmp_path)
        with patch(
            "necmesmailer.cli.add_mailbox",
            side_effect=FileNotFoundError("config.toml vanished"),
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
                    "a@g.com",
                    "--password",
                    "abcdefghijklmnop",
                    "--source",
                    "env",
                ],
            )
        assert result.exit_code == 2, result.output

    def test_add_mailbox_runtime_error_exits_one(self, tmp_path: Path) -> None:
        cfg = _make_initialized_config(tmp_path)
        with patch(
            "necmesmailer.cli.add_mailbox",
            side_effect=RuntimeError("security command failed"),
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
                    "a@g.com",
                    "--password",
                    "abcdefghijklmnop",
                    "--source",
                    "keyring",
                ],
            )
        assert result.exit_code == 1, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "security command failed" in combined


# ---------------------------------------------------------------------------
# add — post-success informational reload (lines 285-286)
# ---------------------------------------------------------------------------


class TestAddPostSuccessReloadFailure:
    def test_load_settings_exception_is_swallowed(self, tmp_path: Path) -> None:
        """When the post-success informational `load_settings` raises, no traceback."""
        cfg = _make_initialized_config(tmp_path)
        # Make add_mailbox succeed; force the optional reload to raise to hit the bare-except.
        with patch("necmesmailer.cli.add_mailbox", return_value=1), patch(
            "necmesmailer.cli.load_settings", side_effect=RuntimeError("bad reload")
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
                    "a@g.com",
                    "--password",
                    "abcdefghijklmnop",
                    "--source",
                    "env",
                ],
                input="n\n",  # decline pennylane
            )
        # Exit 0 — the reload failure is purely informational; failure swallowed.
        assert result.exit_code == 0, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "Traceback" not in combined


# ---------------------------------------------------------------------------
# _run_pennylane_attach_prompt — invalid source + ValueError + RuntimeError
# ---------------------------------------------------------------------------


class TestPennylaneAttachPromptErrors:
    def test_invalid_source_exits_two_with_clean_message(self, tmp_path: Path) -> None:
        """Source other than env/keyring → exit 2, error mentions LITERAL only — never token."""
        cfg = _make_config_with_mailbox(tmp_path, name="boite1")
        result = runner.invoke(
            app,
            ["add", "--config", str(cfg), "--name", "boite1"],
            # Accept pennylane prompt, supply token, choose invalid source
            input="y\nsecret-tok\nbogus\n",
        )
        assert result.exit_code == 2, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "bogus" in combined
        # Token must NEVER appear
        assert "secret-tok" not in combined

    def test_value_error_exits_two(self, tmp_path: Path) -> None:
        cfg = _make_config_with_mailbox(tmp_path, name="boite1")
        with patch(
            "necmesmailer.cli.add_pennylane_to_mailbox",
            side_effect=ValueError("mailbox vanished"),
        ):
            result = runner.invoke(
                app,
                ["add", "--config", str(cfg), "--name", "boite1"],
                input="y\nsecret\nenv\n",
            )
        assert result.exit_code == 2, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "vanished" in combined

    def test_runtime_error_exits_one(self, tmp_path: Path) -> None:
        cfg = _make_config_with_mailbox(tmp_path, name="boite1")
        with patch(
            "necmesmailer.cli.add_pennylane_to_mailbox",
            side_effect=RuntimeError("keyring boom"),
        ):
            result = runner.invoke(
                app,
                ["add", "--config", str(cfg), "--name", "boite1"],
                input="y\nsecret\nkeyring\n",
            )
        assert result.exit_code == 1, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "keyring boom" in combined

    def test_keyring_source_success(self, tmp_path: Path) -> None:
        cfg = _make_config_with_mailbox(tmp_path, name="boite1")
        with patch(
            "necmesmailer.cli.add_pennylane_to_mailbox", return_value=None
        ) as m:
            result = runner.invoke(
                app,
                ["add", "--config", str(cfg), "--name", "boite1"],
                input="y\nsecret-tok\nkeyring\n",
            )
        assert result.exit_code == 0, result.output
        m.assert_called_once()


# ---------------------------------------------------------------------------
# doctor — state DB init OSError
# ---------------------------------------------------------------------------


class TestDoctorStateDbError:
    def test_init_db_oserror_exits_two(self, tmp_path: Path) -> None:
        with patch(
            "necmesmailer.cli.init_db",
            side_effect=PermissionError("readonly"),
        ):
            result = runner.invoke(
                app,
                ["doctor", "--config", "tests/fixtures/sample_config.toml"],
            )
        assert result.exit_code == 2, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "state DB" in combined or "readonly" in combined


# ---------------------------------------------------------------------------
# _pick_mailbox_interactive — direct unit
# ---------------------------------------------------------------------------


class TestPickMailboxInteractive:
    def _mailboxes(self) -> list:
        from necmesmailer.config import MailboxConfig

        return [
            MailboxConfig(name="boite1", email="a@b.com"),
            MailboxConfig(name="boite2", email="c@d.com"),
        ]

    def test_returns_none_for_a_when_allow_all(self) -> None:
        with patch("typer.prompt", return_value="a"):
            assert _pick_mailbox_interactive(self._mailboxes(), allow_all=True) is None

    def test_returns_none_for_all_string(self) -> None:
        with patch("typer.prompt", return_value="ALL"):
            assert _pick_mailbox_interactive(self._mailboxes(), allow_all=True) is None

    def test_returns_none_for_empty_when_default(self) -> None:
        with patch("typer.prompt", return_value=""):
            assert _pick_mailbox_interactive(self._mailboxes(), allow_all=True) is None

    def test_returns_name_for_valid_digit(self) -> None:
        with patch("typer.prompt", return_value="2"):
            assert (
                _pick_mailbox_interactive(self._mailboxes(), allow_all=True) == "boite2"
            )

    def test_retries_on_invalid_then_returns_name(self) -> None:
        """First entry is junk, second is valid digit → eventually returns name."""
        with patch(
            "typer.prompt", side_effect=["foo", "9", "1"]
        ):
            assert (
                _pick_mailbox_interactive(self._mailboxes(), allow_all=True) == "boite1"
            )

    def test_no_all_only_digits_accepted(self) -> None:
        """allow_all=False: 'a' must NOT be accepted, only digits."""
        with patch("typer.prompt", side_effect=["a", "1"]):
            assert (
                _pick_mailbox_interactive(self._mailboxes(), allow_all=False) == "boite1"
            )


# ---------------------------------------------------------------------------
# run command — no mailboxes / single / chosen via flag / unknown / non-TTY
# ---------------------------------------------------------------------------


class TestRunCommand:
    def test_run_no_mailboxes_exits_two(self, tmp_path: Path) -> None:
        cfg = _make_empty_mailboxes_config(tmp_path)
        result = runner.invoke(app, ["run", "--config", str(cfg)])
        assert result.exit_code == 2, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "no mailboxes" in combined.lower() or "add" in combined.lower()

    def test_run_unknown_mailbox_name_exits_two(self, tmp_path: Path) -> None:
        cfg = _make_config_with_mailbox(tmp_path, name="boite1")
        result = runner.invoke(
            app, ["run", "--config", str(cfg), "--mailbox", "nonexistent"]
        )
        assert result.exit_code == 2, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "not found" in combined.lower() or "nonexistent" in combined

    def test_run_single_mailbox_dispatches_to_triage(self, tmp_path: Path) -> None:
        """One mailbox configured → no picker prompt, directly calls triage_mailbox."""
        cfg = _make_config_with_mailbox(tmp_path, name="boite1")
        with patch("necmesmailer.cli.triage_mailbox") as triage_mock:
            result = runner.invoke(app, ["run", "--config", str(cfg)])
        assert result.exit_code == 0, result.output
        triage_mock.assert_called_once()
        # Confirm settings + target were resolved
        args, kwargs = triage_mock.call_args
        assert args[1].name == "boite1"

    def test_run_explicit_mailbox_flag(self, tmp_path: Path) -> None:
        cfg = _make_config_with_two_mailboxes(tmp_path)
        with patch("necmesmailer.cli.triage_mailbox") as triage_mock:
            result = runner.invoke(
                app, ["run", "--config", str(cfg), "--mailbox", "boite2"]
            )
        assert result.exit_code == 0, result.output
        triage_mock.assert_called_once()
        assert triage_mock.call_args.args[1].name == "boite2"

    def test_run_multi_mailbox_no_tty_exits_two(self, tmp_path: Path) -> None:
        """Multi mailbox + no --mailbox + non-TTY stdin → exit 2 with clean error."""
        cfg = _make_config_with_two_mailboxes(tmp_path)
        with patch("sys.stdin.isatty", return_value=False):
            result = runner.invoke(app, ["run", "--config", str(cfg)])
        assert result.exit_code == 2, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "TTY" in combined or "tty" in combined or "mailbox" in combined.lower()

    def test_run_multi_mailbox_tty_uses_picker(self, tmp_path: Path) -> None:
        """Multi mailbox + TTY → calls _pick_mailbox_interactive.

        Click's CliRunner overrides sys.stdin during invoke (isatty=False), so
        we invoke the `run` command function directly with a TTY-like stdin in
        place. The picker is mocked so no real prompt fires.
        """
        from necmesmailer.cli import run as run_cmd
        import sys as _sys

        class _TTYStdin:
            def isatty(self) -> bool:
                return True

        cfg = _make_config_with_two_mailboxes(tmp_path)

        original_stdin = _sys.stdin
        _sys.stdin = _TTYStdin()  # type: ignore[assignment]
        try:
            with patch(
                "necmesmailer.cli._pick_mailbox_interactive",
                return_value="boite2",
            ) as picker, patch("necmesmailer.cli.triage_mailbox") as triage_mock:
                # Direct call — bypasses Typer CliRunner stdin replacement.
                run_cmd(config=cfg, mailbox=None)
        finally:
            _sys.stdin = original_stdin

        picker.assert_called_once()
        triage_mock.assert_called_once()
        assert triage_mock.call_args.args[1].name == "boite2"


# ---------------------------------------------------------------------------
# mailboxes command — empty / non-empty
# ---------------------------------------------------------------------------


class TestMailboxesCommand:
    def test_mailboxes_empty_renders_helpful_message(self, tmp_path: Path) -> None:
        cfg = _make_empty_mailboxes_config(tmp_path)
        result = runner.invoke(app, ["mailboxes", "--config", str(cfg)])
        assert result.exit_code == 0, result.output
        combined = (result.stdout or "") + (result.stderr or "")
        assert "no mailboxes" in combined.lower() or "add" in combined.lower()

    def test_mailboxes_listing_shows_rows(self, tmp_path: Path) -> None:
        cfg = _make_config_with_two_mailboxes(tmp_path)
        result = runner.invoke(app, ["mailboxes", "--config", str(cfg)])
        assert result.exit_code == 0, result.output
        out = result.stdout
        assert "boite1" in out
        assert "boite2" in out
        assert "alice@gmail.com" in out
        assert "bob@gmail.com" in out

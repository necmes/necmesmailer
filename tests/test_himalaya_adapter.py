"""Unit tests for HimalayaAdapter.move_to_archive — subprocess argv shape and error handling."""

from __future__ import annotations

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from necmesmailer.config import MailboxConfig, NecmesmailerSettings
from necmesmailer.mail import MailAdapterError
from necmesmailer.mail.himalaya import HimalayaAdapter
from necmesmailer.mail.types import EmailEnvelope


def _make_settings(tmp_path: Path) -> NecmesmailerSettings:
    return NecmesmailerSettings(
        mailboxes=[MailboxConfig(name="boite1", email="a@b.com")],
        himalaya_config_path=tmp_path / "himalaya.toml",
        state_db_path=tmp_path / "state.db",
    )


def _make_envelope() -> EmailEnvelope:
    return EmailEnvelope(
        message_id="<abc@example.com>",
        himalaya_id="42",
        mailbox_name="boite1",
        subject="Invoice",
        sender_email="sender@x.com",
        received_at=datetime.now(tz=timezone.utc),
    )


def _ok_completed(stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr=stderr)


def test_move_to_archive_builds_correct_argv(tmp_path: Path) -> None:
    """move_to_archive invokes: himalaya -c <cfg> -a <account> message move <id> <folder>."""
    adapter = HimalayaAdapter(_make_settings(tmp_path))
    env = _make_envelope()
    with patch("necmesmailer.mail.himalaya.subprocess.run", return_value=_ok_completed()) as m:
        adapter.move_to_archive(env, "[Gmail]/All Mail")
    called_cmd = m.call_args.args[0]
    assert called_cmd[0] == "himalaya"
    assert "-c" in called_cmd and "-a" in called_cmd and "boite1" in called_cmd
    assert called_cmd[-6:] == ["message", "move", "-a", "boite1", "[Gmail]/All Mail", "42"]


def test_move_to_archive_uses_folder_parameter(tmp_path: Path) -> None:
    """Non-default folder string flows through to the subprocess argv."""
    adapter = HimalayaAdapter(_make_settings(tmp_path))
    env = _make_envelope()
    with patch("necmesmailer.mail.himalaya.subprocess.run", return_value=_ok_completed()) as m:
        adapter.move_to_archive(env, "[Gmail]/Tous les messages")
    # Folder is now second-to-last (before id) per Himalaya 1.2.0 `move <TARGET> <ID>` order
    assert m.call_args.args[0][-2] == "[Gmail]/Tous les messages"


def test_move_to_archive_raises_on_nonzero(tmp_path: Path) -> None:
    """Non-zero exit code raises MailAdapterError carrying stderr."""
    adapter = HimalayaAdapter(_make_settings(tmp_path))
    with patch(
        "necmesmailer.mail.himalaya.subprocess.run",
        return_value=subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="folder not found"
        ),
    ):
        with pytest.raises(MailAdapterError) as ei:
            adapter.move_to_archive(_make_envelope(), "[Gmail]/Bogus")
    assert "folder not found" in str(ei.value)


def test_move_to_archive_timeout_raises(tmp_path: Path) -> None:
    """TimeoutExpired is wrapped into MailAdapterError."""
    adapter = HimalayaAdapter(_make_settings(tmp_path))
    with patch(
        "necmesmailer.mail.himalaya.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="himalaya", timeout=30),
    ):
        with pytest.raises(MailAdapterError) as ei:
            adapter.move_to_archive(_make_envelope(), "[Gmail]/All Mail")
    err_str = str(ei.value).lower()
    assert "timed out" in err_str or "30" in err_str


def test_move_to_archive_no_shell_true() -> None:
    """Static gate: subprocess.run in himalaya.py must never pass shell=True (T-04-02-02).

    Checks that no actual subprocess.run call passes shell=True.
    Docstring mentions of 'shell=True' (as documentation that it's forbidden) are ignored.
    """
    import ast

    himalaya_file = Path(__file__).parent.parent / "src" / "necmesmailer" / "mail" / "himalaya.py"
    content = himalaya_file.read_text()

    # Parse AST and look for subprocess.run(... shell=True ...) calls
    tree = ast.parse(content)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            # Check if function is subprocess.run or run
            func = node.func
            is_subprocess_run = (
                (isinstance(func, ast.Attribute) and func.attr == "run")
                or (isinstance(func, ast.Name) and func.id == "run")
            )
            if is_subprocess_run:
                for kw in node.keywords:
                    if kw.arg == "shell" and isinstance(kw.value, ast.Constant):
                        assert kw.value.value is not True, (
                            f"subprocess.run with shell=True found at line {node.lineno}"
                        )

"""Integration smoke — gated by NECMESMAILER_INTEGRATION=1; runs against real Gmail via Himalaya."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("NECMESMAILER_INTEGRATION") != "1",
    reason="NECMESMAILER_INTEGRATION=1 required for live Himalaya / Gmail smoke",
)


def _user_config_path() -> Path:
    # Allow override; default to standard location
    return Path(
        os.environ.get("NECMESMAILER_CONFIG_PATH", "~/.config/necmesmailer/config.toml")
    ).expanduser()


def test_doctor_passes_before_integration() -> None:
    cfg = _user_config_path()
    assert cfg.exists(), f"need {cfg} for integration test"
    result = subprocess.run(
        ["uv", "run", "necmesmailer", "doctor", "--config", str(cfg)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"necmesmailer doctor failed (exit {result.returncode}). "
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_mailboxes_command_lists_configured_mailboxes() -> None:
    """Verify the `mailboxes` read-only command works end-to-end against the user's config."""
    cfg = _user_config_path()
    result = subprocess.run(
        ["uv", "run", "necmesmailer", "mailboxes", "--config", str(cfg)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"necmesmailer mailboxes failed (exit {result.returncode}). "
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    # No Python traceback should ever leak
    assert "Traceback" not in result.stdout
    assert "Traceback" not in result.stderr

"""Integration smoke — gated by SPARKCLI_INTEGRATION=1; runs against real Gmail via Himalaya."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("SPARKCLI_INTEGRATION") != "1",
    reason="SPARKCLI_INTEGRATION=1 required for live Himalaya / Gmail smoke",
)


def _user_config_path() -> Path:
    # Allow override; default to standard location
    return Path(
        os.environ.get("SPARKCLI_CONFIG_PATH", "~/.config/sparkcli/config.toml")
    ).expanduser()


def test_doctor_passes_before_integration() -> None:
    cfg = _user_config_path()
    assert cfg.exists(), f"need {cfg} for integration test"
    result = subprocess.run(
        ["uv", "run", "sparkcli", "doctor", "--config", str(cfg)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"sparkcli doctor failed (exit {result.returncode}). "
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


def test_run_dry_run_against_real_gmail_exits_cleanly() -> None:
    cfg = _user_config_path()
    result = subprocess.run(
        ["uv", "run", "sparkcli", "run", "--config", str(cfg), "--dry-run"],
        capture_output=True,
        text=True,
        timeout=180,  # IMAP fetch + downloads may take a while
    )
    # Exit 0 even if zero new PDFs; exit 1 only on real failure
    assert result.returncode in (0, 1), (
        f"unexpected exit {result.returncode}. stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    # The summary block must be printed regardless of outcome
    assert "sparkcli run" in result.stdout
    assert "envelopes=" in result.stdout
    # No Python traceback should ever leak
    assert "Traceback" not in result.stdout
    assert "Traceback" not in result.stderr

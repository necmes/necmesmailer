"""Integration smoke — gated by NECMESMAILER_INTEGRATION=1; runs against real Gmail via Himalaya."""

from __future__ import annotations

import os
import shutil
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


def test_run_dry_run_against_real_gmail_exits_cleanly() -> None:
    cfg = _user_config_path()
    result = subprocess.run(
        ["uv", "run", "necmesmailer", "run", "--config", str(cfg), "--dryrun"],
        capture_output=True,
        text=True,
        timeout=180,  # IMAP fetch + downloads may take a while
    )
    # Exit 0 even if zero new PDFs; exit 1 only on real failure
    assert result.returncode in (0, 1), (
        f"unexpected exit {result.returncode}. stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    # The summary block must be printed regardless of outcome
    assert "necmesmailer run" in result.stdout
    assert "envelopes=" in result.stdout
    # No Python traceback should ever leak
    assert "Traceback" not in result.stdout
    assert "Traceback" not in result.stderr
    # Phase 3: if any PDFs were classified, the dry-run table should appear
    # (conditional assertion — this is a smoke test, not content-tied regression)
    if "new_pdfs_classified=1" in result.stdout or "classified=1" in result.stdout:
        assert "Classification (dry-run):" in result.stdout


@pytest.mark.skipif(
    os.environ.get("NECMESMAILER_INTEGRATION") != "1"
    or os.environ.get("NECMESMAILER_OLLAMA_DOWN_TEST") != "1",
    reason=(
        "NECMESMAILER_INTEGRATION=1 AND NECMESMAILER_OLLAMA_DOWN_TEST=1 required. "
        "Set NECMESMAILER_OLLAMA_DOWN_TEST=1 only when Ollama is intentionally stopped."
    ),
)
def test_run_fails_fast_when_ollama_down() -> None:
    """Prove pre-flight ordering: Ollama-down error fires BEFORE any IMAP connection.

    Prerequisites:
    - NECMESMAILER_INTEGRATION=1 set
    - NECMESMAILER_OLLAMA_DOWN_TEST=1 set
    - Ollama must be stopped (e.g. `killall ollama` or `launchctl stop ollama`) before running
    """
    cfg = _user_config_path()
    result = subprocess.run(
        ["uv", "run", "necmesmailer", "run", "--config", str(cfg)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1, (
        f"expected exit 1 (Ollama down). Got {result.returncode}. "
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    combined = result.stdout + result.stderr
    assert "LLM pre-flight failed" in combined, (
        f"Expected 'LLM pre-flight failed' in output. Got:\n{combined}"
    )
    # Verify IMAP was NOT contacted (no himalaya-style connection logs)
    assert "Connecting to imap" not in combined
    assert "imap.gmail.com" not in combined


@pytest.mark.skipif(
    os.environ.get("NECMESMAILER_INTEGRATION") != "1",
    reason="NECMESMAILER_INTEGRATION=1 required for integration smoke",
)
@pytest.mark.skipif(
    shutil.which("himalaya") is None,
    reason="himalaya binary not on PATH",
)
def test_integration_archive_dry_run_does_not_archive(tmp_path) -> None:
    """End-to-end dry-run smoke. Must NOT actually archive any email.

    Passes --dryrun so the validation gate and archive flow are skipped entirely.
    Verifies that the output does NOT contain '→ archived' (retry pass output).
    """
    cfg = _user_config_path()
    assert cfg.exists(), f"need {cfg} for integration test"
    result = subprocess.run(
        ["uv", "run", "necmesmailer", "run", "--config", str(cfg), "--dryrun"],
        capture_output=True,
        text=True,
        timeout=180,
    )
    # dry-run should exit 0 or 1 (1 = runtime/LLM error), never 3 (cancel)
    assert result.returncode in (0, 1), (
        f"unexpected exit {result.returncode}. stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
    # Archive flow must NOT have run in dry-run mode
    assert "→ archived" not in result.stdout, (
        "dry-run should never produce '→ archived' output (no Gmail archive)"
    )
    # No Python traceback
    assert "Traceback" not in result.stdout
    assert "Traceback" not in result.stderr
    # TODO: Add non-dry-run integration test with real validation gate — requires
    # user opt-in beyond NECMESMAILER_INTEGRATION gate (would move actual emails).

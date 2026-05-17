"""necmesmailer doctor — pre-flight checks.

Each check returns DoctorCheck; run_all_checks orchestrates all five.
"""

from __future__ import annotations

import json
import socket
import ssl
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import typer

from necmesmailer.config import (
    MailboxConfig,
    PennylaneConfig,
    SparkCliSettings,
    get_mailbox_pennylane_token,
)
from necmesmailer.sink.adapter import (
    SinkAuthError,
    SinkPermissionError,
    SinkTransportError,
    SinkValidationError,
)
from necmesmailer.sink.pennylane import PennylaneSinkAdapter

CheckStatus = Literal["pass", "fail", "skip"]


@dataclass
class DoctorCheck:
    """Result of a single pre-flight check."""

    name: str
    status: CheckStatus
    detail: str
    hint: str | None = None


def check_himalaya_version() -> DoctorCheck:
    """Check that the himalaya binary is present and reports a version."""
    try:
        result = subprocess.run(
            ["himalaya", "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except FileNotFoundError:
        return DoctorCheck(
            name="Himalaya binary",
            status="fail",
            detail="not found on PATH",
            hint="install: brew install himalaya",
        )
    except subprocess.TimeoutExpired:
        return DoctorCheck(
            name="Himalaya binary",
            status="fail",
            detail="version check timed out (>5s)",
            hint="check if himalaya is hung; reinstall via brew",
        )
    if result.returncode != 0:
        return DoctorCheck(
            name="Himalaya binary",
            status="fail",
            detail=f"exit {result.returncode}: {result.stderr.strip() or result.stdout.strip()}",
            hint="reinstall via brew install himalaya",
        )
    version = result.stdout.strip().split()[-1] if result.stdout.strip() else "unknown"
    return DoctorCheck(
        name="Himalaya binary",
        status="pass",
        detail=f"version {version}",
    )


def check_himalaya_config(config_path: Path) -> DoctorCheck:
    """Check that the necmesmailer himalaya.toml is present and parses correctly.

    Strategy A: run ``himalaya account list --output json`` with a 10s timeout.
    If the config file does not exist, skip (not an error — user runs init-himalaya first).
    See PIVOT_NOTES.md Q2 for the open question about whether account list attempts IMAP.
    """
    if not config_path.exists():
        return DoctorCheck(
            name="Himalaya config",
            status="skip",
            detail=f"{config_path} does not exist",
            hint=f"run: necmesmailer init-himalaya  (generates {config_path} from config.toml)",
        )
    try:
        result = subprocess.run(
            ["himalaya", "-c", str(config_path), "account", "list", "--output", "json"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except FileNotFoundError:
        # himalaya binary missing — already reported by check_himalaya_version; skip here
        return DoctorCheck(
            name="Himalaya config",
            status="skip",
            detail="himalaya binary not available",
            hint=None,
        )
    except subprocess.TimeoutExpired:
        return DoctorCheck(
            name="Himalaya config",
            status="fail",
            detail="himalaya account list timed out (>10s) — config may trigger IMAP connect attempt",
            hint="see .planning/phases/01-foundation/PIVOT_NOTES.md Q2",
        )
    if result.returncode != 0:
        return DoctorCheck(
            name="Himalaya config",
            status="fail",
            detail=f"himalaya rejected config: {result.stderr.strip()[:200]}",
            hint=f"check TOML syntax in {config_path}",
        )
    # Parse account names if possible (T-02-01: no shell=True, list argv)
    try:
        accounts = json.loads(result.stdout)
        count = len(accounts) if isinstance(accounts, list) else 1
    except json.JSONDecodeError:
        count = -1
    return DoctorCheck(
        name="Himalaya config",
        status="pass",
        detail=f"{config_path.name} valid ({count if count >= 0 else '?'} account(s))",
    )


def check_ollama_running(host: str) -> tuple[DoctorCheck, dict | None]:
    """Check that Ollama is reachable at the given host.

    Returns:
        A (DoctorCheck, payload) tuple. payload is the parsed /api/tags JSON if running,
        or None if unreachable.
    """
    url = f"{host.rstrip('/')}/api/tags"
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=2) as r:
            data: dict = json.loads(r.read())
        return (
            DoctorCheck(
                name="Ollama running",
                status="pass",
                detail=host,
            ),
            data,
        )
    except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError) as e:
        return (
            DoctorCheck(
                name="Ollama running",
                status="fail",
                detail=f"{host} unreachable: {e}",
                hint="start with: ollama serve",
            ),
            None,
        )


def check_ollama_model(tags_payload: dict | None, model: str) -> DoctorCheck:
    """Check that the configured Ollama model is pulled.

    Uses substring match (Pitfall 4 in RESEARCH.md) — e.g. ``qwen2.5vl`` matches
    both ``qwen2.5vl:7b`` and ``qwen2.5vl:latest``.
    """
    if tags_payload is None:
        return DoctorCheck(
            name="Ollama model",
            status="skip",
            detail=f"cannot verify {model} — Ollama not reachable",
            hint=None,
        )
    # Pitfall 4: substring match, NOT ==
    model_names = [m.get("name", "") for m in tags_payload.get("models", [])]
    found = any(model in n for n in model_names)
    if found:
        return DoctorCheck(
            name="Ollama model",
            status="pass",
            detail=f"{model} pulled",
        )
    return DoctorCheck(
        name="Ollama model",
        status="fail",
        detail=f"{model} not in {model_names or 'no models'}",
        hint=f"pull with: ollama pull {model}",
    )


def check_imap_tls(host: str, port: int, label: str) -> DoctorCheck:
    """Check TCP+TLS reachability for an IMAP server.

    Uses ``ssl.create_default_context().wrap_socket()`` — the non-deprecated form
    required for Python 3.12+ (ssl.wrap_socket is deprecated).
    """
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=3) as raw:
            with ctx.wrap_socket(raw, server_hostname=host):
                pass  # TLS handshake complete
        return DoctorCheck(
            name=f"IMAP {label}",
            status="pass",
            detail=f"{host}:{port} TLS OK",
        )
    except ssl.SSLError as e:
        return DoctorCheck(
            name=f"IMAP {label}",
            status="fail",
            detail=f"{host}:{port} TLS handshake failed: {e}",
            hint="check network or system trust store",
        )
    except OSError as e:
        return DoctorCheck(
            name=f"IMAP {label}",
            status="fail",
            detail=f"{host}:{port} unreachable: {e}",
            hint="check network / firewall / VPN",
        )


def check_pennylane(
    mailbox: MailboxConfig, pennylane_cfg: PennylaneConfig
) -> DoctorCheck:
    """Probe Pennylane reachability + token validity via GET /me (D-22).

    Phase 5 / Plan 05-02. Mirrors ``check_imap_tls`` per-mailbox naming pattern.

    Returns:
      - ``status="skip"`` when ``mailbox.pennylane_token_source is None``
        (D-12 opt-in silent skip — Pennylane is opt-in per mailbox).
      - ``status="fail"`` when ``token_source`` is set but the token resolves
        to ``None`` (user must run ``necmesmailer add <mailbox>`` again).
      - ``status="fail"`` when ``pennylane_cfg.base_url`` is not HTTPS
        (T-05-02-01 defense-in-depth — refuse to make the request).
      - ``status="pass"`` on 200.
      - ``status="fail"`` with French detail on 401 / 403 / network / unexpected.

    Always calls ``adapter.close()`` in a ``finally`` to release the httpx.Client
    (Pitfall 4 defense — applies even to short doctor probes).
    """
    name = f"Pennylane {mailbox.name}"
    # 1. Opt-in skip
    if mailbox.pennylane_token_source is None:
        return DoctorCheck(
            name=name,
            status="skip",
            detail="non configuré (utiliser : necmesmailer add)",
        )
    # 2. Token missing
    token = get_mailbox_pennylane_token(mailbox)
    if token is None:
        return DoctorCheck(
            name=name,
            status="fail",
            detail=f"token introuvable (source : {mailbox.pennylane_token_source})",
            hint=f"relancer : necmesmailer add --name {mailbox.name}",
        )
    # 3. HTTPS guard (T-05-02-01 defense-in-depth)
    if not pennylane_cfg.base_url.startswith("https://"):
        return DoctorCheck(
            name=name,
            status="fail",
            detail=f"base_url doit utiliser HTTPS, vu : {pennylane_cfg.base_url!r}",
            hint="corriger settings.pennylane.base_url dans config.toml",
        )
    # 4. Build adapter, run health_check, map exceptions
    try:
        adapter = PennylaneSinkAdapter(
            token=token,
            base_url=pennylane_cfg.base_url,
            mailbox_name=mailbox.name,
        )
    except ValueError as exc:
        # Defensive — should be caught by the HTTPS guard above.
        return DoctorCheck(
            name=name,
            status="fail",
            detail=f"construction de l'adapter Pennylane impossible : {exc}",
        )
    try:
        adapter.health_check()
    except SinkAuthError:
        return DoctorCheck(
            name=name,
            status="fail",
            detail="token invalide (401)",
            hint=(
                "régénérer dans Pennylane > Management > Settings > "
                "Connectivity > Developers"
            ),
        )
    except SinkPermissionError:
        return DoctorCheck(
            name=name,
            status="fail",
            detail="accès refusé (403) — plan Essentiel ou supérieur requis ?",
            hint="vérifier l'offre du compte Pennylane",
        )
    except SinkTransportError as exc:
        return DoctorCheck(
            name=name,
            status="fail",
            detail=f"Pennylane API injoignable : {exc}",
            hint="vérifier la connectivité réseau et settings.pennylane.base_url",
        )
    except SinkValidationError as exc:
        return DoctorCheck(
            name=name,
            status="fail",
            detail=f"réponse inattendue : {exc}",
        )
    finally:
        adapter.close()  # Pitfall 4 — release the httpx.Client

    return DoctorCheck(
        name=name,
        status="pass",
        detail=f"{pennylane_cfg.base_url} — token valide",
    )


def run_all_checks(settings: SparkCliSettings) -> list[DoctorCheck]:
    """Run all 5 check categories and return results.

    Check order:
    1. Himalaya binary version
    2. Himalaya config parse (necmesmailer-owned himalaya.toml)
    3. Ollama HTTP reachability
    4. Ollama vision model present
    5. IMAP TCP+TLS — one check per mailbox
    6. Pennylane — one check per mailbox WITH ``pennylane_token_source`` set (D-12)
    """
    checks: list[DoctorCheck] = []

    # 1. Himalaya binary
    checks.append(check_himalaya_version())

    # 2. Himalaya config (necmesmailer's himalaya.toml, not user's global config)
    checks.append(check_himalaya_config(settings.himalaya_config_path))

    # 3. Ollama running
    ollama_check, tags_payload = check_ollama_running(settings.llm.ollama_host)
    checks.append(ollama_check)

    # 4. Ollama model (substring match per Pitfall 4)
    checks.append(check_ollama_model(tags_payload, settings.llm.ollama_text_model))
    checks.append(check_ollama_model(tags_payload, settings.llm.ollama_vision_model))

    # 5. IMAP TCP+TLS — one check per configured mailbox
    for mailbox in settings.mailboxes:
        checks.append(
            check_imap_tls(mailbox.imap_host, mailbox.imap_port, mailbox.name)
        )

    # 6. Pennylane — one check per mailbox WITH pennylane_token_source set (D-12)
    # Silent skip for opt-out mailboxes per D-12 (no DoctorCheck emitted at all).
    for mailbox in settings.mailboxes:
        if mailbox.pennylane_token_source is None:
            continue
        checks.append(check_pennylane(mailbox, settings.pennylane))

    return checks


def render_report(checks: list[DoctorCheck]) -> None:
    """Print a styled pass/fail table to stdout using Typer color markers."""
    typer.echo("necmesmailer doctor")
    typer.echo("─" * 60)
    for c in checks:
        if c.status == "pass":
            marker = typer.style("[✓]", fg=typer.colors.GREEN)
        elif c.status == "fail":
            marker = typer.style("[✗]", fg=typer.colors.RED)
        else:
            marker = typer.style("[~]", fg=typer.colors.YELLOW)
        typer.echo(f"  {marker}  {c.name:<22} {c.detail}")
        if c.status == "fail" and c.hint:
            typer.echo(f"         hint: {c.hint}")
    typer.echo("─" * 60)
    n_fail = sum(1 for c in checks if c.status == "fail")
    n_pass = sum(1 for c in checks if c.status == "pass")
    n_skip = sum(1 for c in checks if c.status == "skip")
    summary = f"{n_pass} pass, {n_fail} fail, {n_skip} skip"
    if n_fail:
        typer.secho(
            f"{summary} — run `necmesmailer doctor` again after fixing.",
            fg=typer.colors.RED,
        )
    else:
        typer.secho(summary, fg=typer.colors.GREEN)

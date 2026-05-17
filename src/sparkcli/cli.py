"""sparkcli CLI entry point — Typer app with --version, doctor (live), run, init-himalaya."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Literal

import typer

from sparkcli import __version__
from sparkcli.config import ConfigError, load_settings
from sparkcli.doctor import render_report, run_all_checks
from sparkcli.himalaya_config import write_himalaya_config
from sparkcli.llm import LLMBackendError, OllamaUnavailableError
from sparkcli.mail import MailAdapterError
from sparkcli.runner import (
    ClassifiedPdf,
    RunResult,
    UnknownMailboxError,
    UserCancelledError,
    run_pipeline,
)
from sparkcli.setup import (
    add_mailbox,
    add_pennylane_to_mailbox,
    init_config,
    mailbox_exists,
)
from sparkcli.state import init_db
from sparkcli.triage import grab_mailbox, triage_mailbox

_NAME_RE = re.compile(r"^[a-z0-9_-]+$")
_DEFAULT_CONFIG = Path("~/.config/sparkcli/config.toml")

app = typer.Typer(
    name="sparkcli",
    help="Auto-classement factures email via Himalaya + LLM.",
    pretty_exceptions_enable=False,
    no_args_is_help=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"sparkcli {__version__}")
        raise typer.Exit(0)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    version: Annotated[
        bool | None,
        typer.Option(
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = None,
) -> None:
    """sparkcli — run `sparkcli doctor` to verify prerequisites, `sparkcli run` for the pipeline."""
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit(0)


@app.command("init")
def init(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to write config.toml (default: ~/.config/sparkcli/config.toml).",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Overwrite existing config (DANGER: loses existing mailboxes).",
        ),
    ] = False,
) -> None:
    """Create config dir + starter config.toml + state dir. Run once before `sparkcli add`."""
    cfg_path = config if config is not None else _DEFAULT_CONFIG
    try:
        written = init_config(Path(cfg_path), force=force)
    except FileExistsError as e:
        typer.secho(f"sparkcli: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None

    typer.secho(f"sparkcli: config written to {written}", fg=typer.colors.GREEN)
    typer.echo("Run `sparkcli add` to register your first Gmail account.")
    raise typer.Exit(0)


@app.command("add")
def add(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to config.toml (default: ~/.config/sparkcli/config.toml).",
        ),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option("--name", "-n", help="Mailbox name (lowercase, e.g. 'boite1')."),
    ] = None,
    email: Annotated[
        str | None,
        typer.Option("--email", "-e", help="Gmail address."),
    ] = None,
    password: Annotated[
        str | None,
        typer.Option(
            "--password",
            "-p",
            help="16-char Gmail App Password (prefer interactive prompt).",
        ),
    ] = None,
    source: Annotated[
        str | None,
        typer.Option(
            "--source", "-s", help="Secret storage: keyring (default) or env."
        ),
    ] = None,
    french_locale: Annotated[
        bool,
        typer.Option(
            "--french-locale",
            help="Use French Gmail archive folder '[Gmail]/Tous les messages'.",
        ),
    ] = False,
) -> None:
    """Register a Gmail mailbox: store App Password + append config + regenerate himalaya.toml.

    Phase 5 (D-08): after the Gmail block succeeds, prompts to attach a Pennylane
    workspace to the mailbox. Decline = exit 0, accept = store token via env/keyring
    + write ``pennylane_token_source`` to the matching ``[[mailboxes]]`` block.

    Phase 5 (D-09): if ``--name`` matches an existing mailbox, ALL Gmail prompts
    are skipped — the flow goes directly to the Pennylane prompt so users can
    attach Pennylane to an existing mailbox without manual TOML editing.
    """
    cfg_path = (
        Path(config).expanduser()
        if config is not None
        else _DEFAULT_CONFIG.expanduser()
    )

    if not cfg_path.exists():
        typer.secho(
            f"sparkcli: no config found at {cfg_path}. Run `sparkcli init` first.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2) from None

    # ------------------------------------------------------------------
    # D-09: when --name matches an existing mailbox, skip the Gmail block
    # entirely and route to the Pennylane attach prompt.
    # ------------------------------------------------------------------
    if name is not None:
        if not _NAME_RE.match(name):
            typer.secho(
                f"sparkcli: invalid name '{name}'. Must match ^[a-z0-9_-]+$ "
                "(lowercase letters, digits, hyphens, underscores).",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(2) from None
        if mailbox_exists(cfg_path, name):
            typer.secho(
                f"Mailbox {name!r} existe déjà — attachement Pennylane uniquement.",
                fg=typer.colors.CYAN,
            )
            _run_pennylane_attach_prompt(cfg_path, name)
            raise typer.Exit(0)

    # ------------------------------------------------------------------
    # Standard new-mailbox flow (Gmail + optional Pennylane prompt).
    # ------------------------------------------------------------------
    # -- name
    if name is None:
        while True:
            name = typer.prompt("Mailbox name (lowercase, e.g. 'boite1')")
            if _NAME_RE.match(name):
                # If the typed name matches an existing mailbox, route to attach mode.
                if mailbox_exists(cfg_path, name):
                    typer.secho(
                        f"Mailbox {name!r} existe déjà — attachement Pennylane uniquement.",
                        fg=typer.colors.CYAN,
                    )
                    _run_pennylane_attach_prompt(cfg_path, name)
                    raise typer.Exit(0)
                break
            typer.secho(
                f"Invalid name '{name}'. Must match ^[a-z0-9_-]+$.",
                fg=typer.colors.RED,
                err=True,
            )

    # -- email
    if email is None:
        email = typer.prompt("Gmail address")

    # -- password
    if password is None:
        while True:
            raw_pw = typer.prompt(
                "Gmail App Password (16 chars, spaces allowed)", hide_input=True
            )
            stripped = raw_pw.replace(" ", "")
            if len(stripped) == 16:
                password = raw_pw
                break
            typer.secho(
                f"Password must be 16 characters (got {len(stripped)} after stripping spaces). "
                "Google App Passwords are exactly 16 characters.",
                fg=typer.colors.RED,
                err=True,
            )
    else:
        # Validate length provided via flag
        stripped_check = password.replace(" ", "")
        if len(stripped_check) != 16:
            typer.secho(
                f"sparkcli: invalid App Password: expected 16 characters after stripping spaces, "
                f"got {len(stripped_check)}.",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(2) from None

    # -- source
    password_source: Literal["keyring", "env"]
    if source is None:
        source_input = typer.prompt("Password storage [keyring/env]", default="keyring")
        password_source = "env" if source_input.strip().lower() == "env" else "keyring"
    elif source.strip().lower() == "env":
        password_source = "env"
    else:
        password_source = "keyring"

    # -- french locale (if not passed as flag, skip interactive since default is False)
    # (The flag is already False by default; interactive prompt only without --french-locale)

    try:
        total = add_mailbox(
            cfg_path,
            name=name,
            email=email,
            password=password,
            password_source=password_source,
            french_locale=french_locale,
        )
    except FileNotFoundError as e:
        typer.secho(f"sparkcli: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    except ValueError as e:
        typer.secho(f"sparkcli: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    except RuntimeError as e:
        typer.secho(f"sparkcli: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None

    typer.secho(
        f"sparkcli: mailbox '{name}' added. Total: {total} mailbox(es). "
        "Run `sparkcli doctor` to verify.",
        fg=typer.colors.GREEN,
    )

    # Surface the detected Gmail archive folder so the user knows which locale
    # `add_mailbox` resolved to (e.g. EN `[Gmail]/All Mail` vs FR `[Gmail]/Tous
    # les messages`). The probe is best-effort; if it failed, the placeholder
    # value remains and the user can edit config.toml manually.
    try:
        from sparkcli.config import load_settings

        reloaded = load_settings(cfg_path)
        for mb in reloaded.mailboxes:
            if mb.name == name:
                typer.secho(
                    f"sparkcli: archive folder for '{name}' = "
                    f"'{mb.gmail_archive_folder}' (auto-detected).",
                    fg=typer.colors.BLUE,
                )
                break
    except Exception:  # noqa: BLE001 — purely informational, don't break the flow
        pass

    # D-08: optional Pennylane prompt after a successful Gmail add.
    _run_pennylane_attach_prompt(cfg_path, name)

    raise typer.Exit(0)


def _run_pennylane_attach_prompt(cfg_path: Path, name: str) -> None:
    """Prompt to attach Pennylane to ``name``; on yes, call ``add_pennylane_to_mailbox``.

    Decline = silent return (caller exits cleanly). On invalid source, raise
    Typer.Exit(2) — the error message references only the source LITERAL,
    NEVER the token value (T-05-02-04).
    """
    if not typer.confirm("Add Pennylane to this mailbox?", default=False):
        typer.secho("Aucune modification Pennylane.", fg=typer.colors.YELLOW)
        return
    # D-08: opaque tokens — no length validation.
    token = typer.prompt("Pennylane API token", hide_input=True)
    source_input = typer.prompt("Token storage [env/keyring]", default="env")
    source = source_input.strip().lower()
    if source not in ("env", "keyring"):
        # T-05-02-04 — error mentions source LITERAL only, NEVER the token.
        typer.secho(
            f"sparkcli: source Pennylane invalide: {source!r} "
            "(attendu : 'env' ou 'keyring').",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2) from None
    try:
        add_pennylane_to_mailbox(
            cfg_path,
            name=name,
            token=token,
            token_source=source,  # type: ignore[arg-type]
        )
    except ValueError as e:
        # Defensive — _run_pennylane_attach_prompt is only called for known-good names,
        # but a race could still trip this.
        typer.secho(f"sparkcli: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    except RuntimeError as e:
        typer.secho(f"sparkcli: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None
    typer.secho(
        f"✓ Pennylane attaché à {name} (source : {source})",
        fg=typer.colors.GREEN,
    )


def _load_settings_or_exit(config_path: Path | None = None):
    """Load settings, mapping ConfigError to exit code 2 with a clean error message."""
    try:
        return load_settings(config_path)
    except ConfigError as e:
        typer.secho(f"sparkcli: config error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None


@app.command("doctor")
def doctor(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to sparkcli config.toml (default: ~/.config/sparkcli/config.toml).",
        ),
    ] = None,
) -> None:
    """Verify prerequisites: Himalaya, Ollama, IMAP reachability for each configured mailbox."""
    settings = _load_settings_or_exit(config)

    # Bootstrap state DB (idempotent) — also surfaces write-permission errors early
    try:
        init_db(settings.state_db_path)
    except OSError as e:
        typer.secho(
            f"sparkcli: cannot create state DB at {settings.state_db_path}: {e}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2) from None

    checks = run_all_checks(settings)
    render_report(checks)
    if any(c.status == "fail" for c in checks):
        raise typer.Exit(1)
    raise typer.Exit(0)


@app.command("init-himalaya")
def init_himalaya(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to sparkcli config.toml."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite existing himalaya.toml."),
    ] = False,
) -> None:
    """Generate ~/.config/sparkcli/himalaya.toml from config.toml."""
    settings = _load_settings_or_exit(config)
    target = settings.himalaya_config_path
    if target.exists() and not force:
        typer.secho(
            f"sparkcli: {target} already exists. Use --force to overwrite.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)
    written = write_himalaya_config(settings)
    typer.secho(f"sparkcli: wrote {written}", fg=typer.colors.GREEN)
    raise typer.Exit(0)


def _pick_mailbox_interactive(mailboxes: list, allow_all: bool = True) -> str | None:
    """Prompt user to pick a mailbox.

    Returns the chosen name, or None for ALL (only when allow_all=True).
    When allow_all=False, only numeric choices are accepted (single mailbox required).
    """
    typer.echo("")
    typer.echo("Mailboxes configurées :")
    for i, mb in enumerate(mailboxes, start=1):
        typer.echo(f"  {i}. {mb.name:<16} ({mb.email})")
    if allow_all:
        typer.echo(f"  a. ALL ({len(mailboxes)} mailboxes)")
    typer.echo("")
    prompt_text = "Choix (numéro ou 'a' pour ALL)" if allow_all else "Choix (numéro)"
    default = "a" if allow_all else "1"
    while True:
        choice = typer.prompt(prompt_text, default=default).strip().lower()
        if allow_all and choice in ("a", "all", ""):
            return None
        if choice.isdigit():
            idx = int(choice)
            if 1 <= idx <= len(mailboxes):
                return mailboxes[idx - 1].name
        typer.secho("  → entrée invalide", fg=typer.colors.YELLOW)


@app.command("triage")
def triage(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to sparkcli config.toml."),
    ] = None,
    mailbox: Annotated[
        str | None,
        typer.Option(
            "--mailbox",
            "-m",
            help="Mailbox to triage (skips interactive picker).",
        ),
    ] = None,
) -> None:
    """Interactive TUI: list INBOX emails, multi-select, archive to Gmail All Mail.

    Viewport rows configurable via `triage.viewport_rows` in config.toml (default 20).
    Keybinds: ↑↓/jk navigate · space toggle · a all · n none · enter archive · r refresh · q quit.
    """
    settings = _load_settings_or_exit(config)
    if not settings.mailboxes:
        typer.secho(
            "sparkcli: no mailboxes configured. Run `sparkcli add` first.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)

    # Resolve which mailbox to triage
    chosen_name: str | None = mailbox
    if chosen_name is None:
        if len(settings.mailboxes) == 1:
            chosen_name = settings.mailboxes[0].name
        else:
            import sys

            if not sys.stdin.isatty():
                typer.secho(
                    "sparkcli: triage requires a TTY (or pass --mailbox <name>).",
                    fg=typer.colors.RED,
                    err=True,
                )
                raise typer.Exit(2)
            chosen_name = _pick_mailbox_interactive(settings.mailboxes, allow_all=False)

    target = next((mb for mb in settings.mailboxes if mb.name == chosen_name), None)
    if target is None:
        typer.secho(
            f"sparkcli: mailbox '{chosen_name}' not found in config.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)

    triage_mailbox(settings, target, db_path=settings.state_db_path)


@app.command("grab")
def grab(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to sparkcli config.toml."),
    ] = None,
    mailbox: Annotated[
        str | None,
        typer.Option(
            "--mailbox",
            "-m",
            help="Mailbox to grab from (skips interactive picker).",
        ),
    ] = None,
) -> None:
    """Interactive TUI: select INBOX emails → download their PDF attachments + archive.

    Download path: settings.output.root in config.toml (default ~/Downloads).
    If the configured path is empty or doesn't exist, prompts with autocomplete picker.

    Keybinds: ↑↓/jk navigate · space toggle · a all · n none · enter download+archive · r refresh · q quit.
    """
    settings = _load_settings_or_exit(config)
    if not settings.mailboxes:
        typer.secho(
            "sparkcli: no mailboxes configured. Run `sparkcli add` first.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)

    chosen_name: str | None = mailbox
    if chosen_name is None:
        if len(settings.mailboxes) == 1:
            chosen_name = settings.mailboxes[0].name
        else:
            import sys

            if not sys.stdin.isatty():
                typer.secho(
                    "sparkcli: grab requires a TTY (or pass --mailbox <name>).",
                    fg=typer.colors.RED,
                    err=True,
                )
                raise typer.Exit(2)
            chosen_name = _pick_mailbox_interactive(settings.mailboxes, allow_all=False)

    target = next((mb for mb in settings.mailboxes if mb.name == chosen_name), None)
    if target is None:
        typer.secho(
            f"sparkcli: mailbox '{chosen_name}' not found in config.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)

    grab_mailbox(settings, target, db_path=settings.state_db_path)


@app.command("mailboxes")
def mailboxes(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to sparkcli config.toml."),
    ] = None,
) -> None:
    """List configured Gmail mailboxes."""
    settings = _load_settings_or_exit(config)
    if not settings.mailboxes:
        typer.secho(
            "sparkcli: no mailboxes configured. Run `sparkcli add` to register one.",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(0)
    typer.echo(f"sparkcli: {len(settings.mailboxes)} mailbox(es) configurée(s)")
    typer.echo("")
    typer.echo(
        f"  {'#':>3}  {'name':<16}  {'email':<32}  {'auth':<14}  {'archive folder'}"
    )
    typer.echo("  " + "-" * 90)
    for i, mb in enumerate(settings.mailboxes, start=1):
        typer.echo(
            f"  {i:>3}  {mb.name:<16}  {mb.email:<32}  "
            f"{mb.password_source:<14}  {mb.gmail_archive_folder}"
        )


def _print_classification_table(result: RunResult) -> None:
    """Render the dry-run classification table to stdout (Success Criterion #1)."""
    entries: list[tuple[str, ClassifiedPdf]] = [
        (mb.name, c) for mb in result.per_mailbox for c in mb.classified
    ]
    if not entries:
        return
    typer.echo("")
    typer.echo("Classification (dry-run):")
    typer.echo(
        f"  {'#':>3}  {'mailbox':<14}  {'invoice':<7}  {'doc_type':<12}  "
        f"{'company':<24}  {'date':<10}  {'amb':<3}  {'conf':<5}"
    )
    typer.echo("  " + "-" * 90)
    for i, (mbname, c) in enumerate(entries, start=1):
        md = c.metadata
        typer.echo(
            f"  {i:>3}  {mbname:<14}  "
            f"{'YES' if md.is_invoice else 'no':<7}  "
            f"{md.document_type:<12}  "
            f"{(md.company_normalized or md.company_raw)[:24]:<24}  "
            f"{(md.invoice_date or '?'):<10}  "
            f"{'AMB' if md.date_ambiguous else '':<3}  "
            f"{md.confidence:<5.2f}"
        )


@app.command("run")
def run(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to sparkcli config.toml."),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dryrun",
            help="Fetch and download PDFs to /tmp/sparkcli but do not write to state DB.",
        ),
    ] = False,
    mailbox: Annotated[
        str | None,
        typer.Option(
            "--mailbox",
            "-m",
            help="Limit run to a single mailbox by name (matches config.toml [[mailboxes]] name).",
        ),
    ] = None,
) -> None:
    """Fetch INBOX emails with PDF attachments, download to /tmp/sparkcli, dedup, optionally record state.

    Phase 2 scope: fetch + download + state. Phase 3 adds LLM classification; Phase 4 adds archival.
    """
    settings = _load_settings_or_exit(config)

    # Interactive mailbox picker when no --mailbox flag, multiple mailboxes, and TTY available.
    if mailbox is None and len(settings.mailboxes) > 1:
        import sys

        if sys.stdin.isatty():
            mailbox = _pick_mailbox_interactive(settings.mailboxes)

    try:
        init_db(settings.state_db_path)
    except OSError as e:
        typer.secho(
            f"sparkcli: cannot create state DB at {settings.state_db_path}: {e}",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2) from None

    try:
        result: RunResult = run_pipeline(
            settings,
            dry_run=dry_run,
            mailbox_filter=mailbox,
        )
    except UnknownMailboxError as e:
        typer.secho(f"sparkcli: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    except LLMBackendError as e:
        # Pre-flight failure (Ollama down, model missing, Claude key invalid).
        # Success Criterion #5: clear error, exit before IMAP work (run_pipeline guarantees this).
        typer.secho(
            f"sparkcli: LLM pre-flight failed: {e}", fg=typer.colors.RED, err=True
        )
        if isinstance(e, OllamaUnavailableError) and "ollama serve" not in str(e):
            typer.secho(
                "sparkcli: hint: start Ollama with 'ollama serve'",
                fg=typer.colors.YELLOW,
                err=True,
            )
        raise typer.Exit(1) from None
    except UserCancelledError:
        # CLI-05: user typed 'cancel' at validation gate → exit 3 (T-04-02-08: no traceback)
        typer.secho("sparkcli: cancelled by user", fg=typer.colors.YELLOW, err=True)
        raise typer.Exit(3) from None
    except MailAdapterError as e:
        typer.secho(f"sparkcli: mail adapter error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None

    if dry_run and result.success:
        _print_classification_table(result)

    raise typer.Exit(0 if result.success else 1)


if __name__ == "__main__":
    app()

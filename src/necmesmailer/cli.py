"""necmesmailer CLI entry point — Typer app with --version, doctor (live), run (interactive TUI), init-himalaya."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Literal

import typer

from necmesmailer import __version__
from necmesmailer.config import ConfigError, load_settings
from necmesmailer.doctor import render_report, run_all_checks
from necmesmailer.himalaya_config import write_himalaya_config
from necmesmailer.setup import (
    add_mailbox,
    add_pennylane_to_mailbox,
    init_config,
    mailbox_exists,
)
from necmesmailer.state import init_db
from necmesmailer.triage import triage_mailbox

_NAME_RE = re.compile(r"^[a-z0-9_-]+$")
_DEFAULT_CONFIG = Path("~/.config/necmesmailer/config.toml")

app = typer.Typer(
    name="necmesmailer",
    help="Triage manuel des factures Gmail via Himalaya, avec push Pennylane optionnel.",
    pretty_exceptions_enable=False,
    no_args_is_help=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"necmesmailer {__version__}")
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
    """necmesmailer — run `necmesmailer doctor` to verify prerequisites, `necmesmailer run` for the pipeline."""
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
            help="Path to write config.toml (default: ~/.config/necmesmailer/config.toml).",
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
    """Create config dir + starter config.toml + state dir. Run once before `necmesmailer add`."""
    cfg_path = config if config is not None else _DEFAULT_CONFIG
    try:
        written = init_config(Path(cfg_path), force=force)
    except FileExistsError as e:
        typer.secho(f"necmesmailer: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None

    typer.secho(f"necmesmailer: config written to {written}", fg=typer.colors.GREEN)
    typer.echo("Run `necmesmailer add` to register your first Gmail account.")
    raise typer.Exit(0)


@app.command("add")
def add(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to config.toml (default: ~/.config/necmesmailer/config.toml).",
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
            f"necmesmailer: no config found at {cfg_path}. Run `necmesmailer init` first.",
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
                f"necmesmailer: invalid name '{name}'. Must match ^[a-z0-9_-]+$ "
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
                f"necmesmailer: invalid App Password: expected 16 characters after stripping spaces, "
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
        typer.secho(f"necmesmailer: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    except ValueError as e:
        typer.secho(f"necmesmailer: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    except RuntimeError as e:
        typer.secho(f"necmesmailer: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from None

    typer.secho(
        f"necmesmailer: mailbox '{name}' added. Total: {total} mailbox(es). "
        "Run `necmesmailer doctor` to verify.",
        fg=typer.colors.GREEN,
    )

    # Surface the detected Gmail archive folder so the user knows which locale
    # `add_mailbox` resolved to (e.g. EN `[Gmail]/All Mail` vs FR `[Gmail]/Tous
    # les messages`). The probe is best-effort; if it failed, the placeholder
    # value remains and the user can edit config.toml manually.
    try:
        from necmesmailer.config import load_settings

        reloaded = load_settings(cfg_path)
        for mb in reloaded.mailboxes:
            if mb.name == name:
                typer.secho(
                    f"necmesmailer: archive folder for '{name}' = "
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
            f"necmesmailer: source Pennylane invalide: {source!r} "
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
        typer.secho(f"necmesmailer: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None
    except RuntimeError as e:
        typer.secho(f"necmesmailer: {e}", fg=typer.colors.RED, err=True)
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
        typer.secho(f"necmesmailer: config error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from None


@app.command("doctor")
def doctor(
    config: Annotated[
        Path | None,
        typer.Option(
            "--config",
            "-c",
            help="Path to necmesmailer config.toml (default: ~/.config/necmesmailer/config.toml).",
        ),
    ] = None,
) -> None:
    """Verify prerequisites: Himalaya install, IMAP reachability, optional Pennylane probe per mailbox."""
    settings = _load_settings_or_exit(config)

    # Bootstrap state DB (idempotent) — also surfaces write-permission errors early
    try:
        init_db(settings.state_db_path)
    except OSError as e:
        typer.secho(
            f"necmesmailer: cannot create state DB at {settings.state_db_path}: {e}",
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
        typer.Option("--config", "-c", help="Path to necmesmailer config.toml."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite existing himalaya.toml."),
    ] = False,
) -> None:
    """Generate ~/.config/necmesmailer/himalaya.toml from config.toml."""
    settings = _load_settings_or_exit(config)
    target = settings.himalaya_config_path
    if target.exists() and not force:
        typer.secho(
            f"necmesmailer: {target} already exists. Use --force to overwrite.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(1)
    written = write_himalaya_config(settings)
    typer.secho(f"necmesmailer: wrote {written}", fg=typer.colors.GREEN)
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


@app.command("run")
def run(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to necmesmailer config.toml."),
    ] = None,
    mailbox: Annotated[
        str | None,
        typer.Option(
            "--mailbox",
            "-m",
            help="Mailbox to run on (skips interactive picker).",
        ),
    ] = None,
) -> None:
    """Interactive TUI: list INBOX emails, multi-select, download PDFs, archive, push to Pennylane.

    Viewport rows configurable via `triage.viewport_rows` in config.toml (default 20).

    Keybinds:
    - ↑↓/jk navigate · space toggle · a all · n none
    - r read email body · F5/c-r refresh · q/esc quit
    - d  download PDF(s) of cursor row (d·d = remaining non-PDF). With selection = bulk DL.
    - e  archive cursor row (or whole selection if any row is selected).
    - p  push downloaded PDF(s) to Pennylane (with selection = bulk push). ZIP-only mails
         prompt before extract.
    - enter archive whole selection (legacy alias of `e` when selection non-empty).
    """
    settings = _load_settings_or_exit(config)
    if not settings.mailboxes:
        typer.secho(
            "necmesmailer: no mailboxes configured. Run `necmesmailer add` first.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)

    # Resolve which mailbox to run on
    chosen_name: str | None = mailbox
    if chosen_name is None:
        if len(settings.mailboxes) == 1:
            chosen_name = settings.mailboxes[0].name
        else:
            import sys

            if not sys.stdin.isatty():
                typer.secho(
                    "necmesmailer: run requires a TTY (or pass --mailbox <name>).",
                    fg=typer.colors.RED,
                    err=True,
                )
                raise typer.Exit(2)
            chosen_name = _pick_mailbox_interactive(settings.mailboxes, allow_all=False)

    target = next((mb for mb in settings.mailboxes if mb.name == chosen_name), None)
    if target is None:
        typer.secho(
            f"necmesmailer: mailbox '{chosen_name}' not found in config.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(2)

    triage_mailbox(settings, target, db_path=settings.state_db_path)


@app.command("mailboxes")
def mailboxes(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to necmesmailer config.toml."),
    ] = None,
) -> None:
    """List configured Gmail mailboxes."""
    settings = _load_settings_or_exit(config)
    if not settings.mailboxes:
        typer.secho(
            "necmesmailer: no mailboxes configured. Run `necmesmailer add` to register one.",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(0)
    typer.echo(f"necmesmailer: {len(settings.mailboxes)} mailbox(es) configurée(s)")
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


if __name__ == "__main__":
    app()

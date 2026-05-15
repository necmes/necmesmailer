"""Interactive TUI to triage Gmail INBOX emails and archive selected ones via Himalaya.

Lighter than `sparkcli run` — no LLM classification, no PDF download, no validation table.
Pure email-list + multi-select + archive flow.

Keybinds:
- ↑ ↓ (or j k)   navigate
- space          toggle selection
- enter          archive selected emails to [Gmail]/All Mail (= "done" in Spark)
- r              refresh email list (re-fetch from Gmail)
- q              quit without archiving
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

import typer

from sparkcli.config import MailboxConfig, SparkCliSettings
from sparkcli.mail import EmailEnvelope, MailAdapterError
from sparkcli.mail.himalaya import HimalayaAdapter

if TYPE_CHECKING:
    pass


def _format_envelope(env: EmailEnvelope) -> str:
    """One-line label for an envelope: subject | sender | date.

    Subject first because it's the most useful signal. Compact widths so it fits
    in a narrow terminal without simple-term-menu truncating to invisibility.
    """
    date_str = env.received_at.strftime("%m-%d %H:%M") if env.received_at else "?"
    sender = (env.sender_email or "?").split("@")[0]  # username only, shorter
    subj = (env.subject or "(no subject)").replace("\n", " ").replace("\r", " ")
    return f"{subj[:60]:<60}  {sender[:20]:<20}  {date_str}"


def _fetch_envelopes(
    adapter: HimalayaAdapter, mailbox: MailboxConfig
) -> list[EmailEnvelope]:
    """Fetch INBOX envelopes for the given mailbox. Returns empty list on error (logged)."""
    try:
        return adapter.list_inbox_envelopes(mailbox)
    except MailAdapterError as exc:
        typer.secho(f"sparkcli: fetch failed for '{mailbox.name}': {exc}", fg=typer.colors.RED, err=True)
        return []


def triage_mailbox(settings: SparkCliSettings, mailbox: MailboxConfig) -> None:
    """Run the interactive triage TUI for one mailbox.

    Loops: fetch → show menu → action → repeat (refresh) OR exit.
    """
    # Imported lazily so test collection doesn't fail in non-TTY CI.
    from simple_term_menu import TerminalMenu

    adapter = HimalayaAdapter(settings)
    folder = mailbox.gmail_archive_folder

    while True:
        typer.echo(f"\n◆ Fetch [{mailbox.name}] — INBOX …")
        envelopes = _fetch_envelopes(adapter, mailbox)
        if not envelopes:
            typer.secho(
                f"sparkcli: INBOX [{mailbox.name}] is empty or unreachable.",
                fg=typer.colors.YELLOW,
            )
            break

        items = [_format_envelope(e) for e in envelopes]
        title = f"Triage [{mailbox.name}] — {len(envelopes)} email(s) INBOX"
        status_bar = (
            "↑↓ / j k navigate  ·  space toggle  ·  enter archive sélectionnés"
            "  ·  r refresh  ·  q / esc quit"
        )
        menu = TerminalMenu(
            items,
            multi_select=True,
            show_multi_select_hint=False,
            multi_select_select_on_accept=False,
            multi_select_empty_ok=True,
            title=title,
            status_bar=status_bar,
            status_bar_style=("fg_yellow",),
            accept_keys=("enter", "r"),
            quit_keys=("escape", "q"),
            clear_screen=True,
            cycle_cursor=True,
            menu_highlight_style=("bg_blue", "fg_yellow", "bold"),
            menu_cursor_style=("fg_cyan", "bold"),
        )

        sel = menu.show()
        key = menu.chosen_accept_key  # "enter" or "r" or None

        if key == "r":
            # User pressed r — refresh: re-loop and re-fetch
            continue

        if sel is None or key is None:
            # User pressed q / escape: exit without action
            typer.echo("sparkcli: triage aborted, no archive done.")
            break

        # Enter pressed → archive selected envelopes
        if not sel:
            typer.echo("sparkcli: nothing selected, nothing archived.")
            break

        # `sel` is tuple[int, ...] of selected indices when multi_select=True
        selected_envelopes = [envelopes[i] for i in sel]
        typer.echo(
            f"\n◆ Archive [{mailbox.name}] — {len(selected_envelopes)} email(s) → {folder}"
        )

        success = 0
        failed = 0
        for env in selected_envelopes:
            label = _format_envelope(env)[:80]
            try:
                adapter.move_to_archive(env, folder)
                typer.secho(f"  ✓ {label}", fg=typer.colors.GREEN)
                success += 1
            except MailAdapterError as exc:
                typer.secho(f"  ✗ {label}  → {exc}", fg=typer.colors.RED)
                failed += 1

        typer.echo(f"\nsparkcli: {success} archived, {failed} failed.")
        # After archive, ask whether to refresh and continue, or quit
        if not typer.confirm("Re-fetch and continue?", default=False):
            break

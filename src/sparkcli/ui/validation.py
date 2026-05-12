"""sparkcli ui — Rich validation table + OK/KO parser + interactive prompt (UI-01, UI-02, UI-03)."""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import typer
from rich.console import Console
from rich.table import Table

from sparkcli.llm.types import InvoiceMetadata
from sparkcli.mail.types import EmailEnvelope

MAX_PROMPT_RETRIES = 3

DecisionAction = Literal["accept_all", "reject_ids", "reject_all", "cancel"]


@dataclass(frozen=True)
class ParsedDecision:
    """Immutable result of parsing a user validation decision.

    action values:
    - "accept_all": user accepted all detected invoices (OK)
    - "reject_ids": user rejected specific IDs (KO <ids>)
    - "reject_all": user rejected all (KO all)
    - "cancel": user cancelled the run (cancel / quit / q)
    """

    action: DecisionAction
    reject_ids: frozenset[int] = field(default_factory=frozenset)


@dataclass
class ValidationEntry:
    """One classified PDF ready for user validation.

    Constructed by the runner from ClassifiedPdf + computed dest_path.
    dest_path=None means destination not yet computed (shown as '?' in table).
    """

    envelope: EmailEnvelope
    metadata: InvoiceMetadata
    pdf_path: Path
    dest_path: Path | None  # None until runner computes it; rendered as "?"
    used_fallback_date: bool = False


def parse_decision(raw: str, n: int) -> ParsedDecision | None:
    """Parse user input for the OK/KO validation gate.

    Returns ParsedDecision on valid input, None to signal re-prompt.

    Args:
        raw: Raw user-provided string.
        n: Total number of entries (used for range validation of IDs).

    Accepts (case-insensitive, whitespace-tolerant):
    - empty / whitespace-only → None (re-prompt; NEVER accept_all on empty)
    - "ok" → accept_all
    - "cancel" / "quit" / "q" → cancel
    - "ko all" → reject_all
    - "ko <ids>" → reject_ids; ids are space/comma-separated ints in [1..n];
      duplicates silently deduplicated; OOB or non-integer → None (re-prompt)
    """
    s = raw.strip().lower()
    if not s:
        return None
    if s == "ok":
        return ParsedDecision("accept_all")
    if s in ("cancel", "quit", "q"):
        return ParsedDecision("cancel")
    if s == "ko all":
        return ParsedDecision("reject_all")
    m = re.match(r"^ko\s+(.+)$", s)
    if not m:
        return None
    parts = [p for p in re.split(r"[\s,]+", m.group(1).strip()) if p]
    if not parts:
        return None
    ids: set[int] = set()
    for p in parts:
        try:
            i = int(p)
        except ValueError:
            return None
        if not (1 <= i <= n):
            return None
        ids.add(i)
    if not ids:
        return None
    return ParsedDecision("reject_ids", frozenset(ids))


def render_table(entries: list[ValidationEntry]) -> None:
    """Render a Rich table of classified invoices to stdout.

    Columns: #, Mailbox, Sender, Company, Date, [~] warning, Conf, Destination

    Warning marker [~] is shown when ANY of:
    - metadata.date_ambiguous is True
    - metadata.confidence < 0.7
    - entry.used_fallback_date is True
    """
    console = Console()
    if not entries:
        console.print("[dim]No invoices detected.[/dim]")
        return
    table = Table(
        show_header=True,
        header_style="bold blue",
        title="Detected Invoices",
    )
    table.add_column("#", style="cyan", width=3, no_wrap=True)
    table.add_column("Mailbox", max_width=14, no_wrap=True, overflow="ellipsis")
    table.add_column("Sender", max_width=22, no_wrap=True, overflow="ellipsis")
    table.add_column("Company", max_width=24, no_wrap=True, overflow="ellipsis")
    table.add_column("Date", width=22, no_wrap=True)
    table.add_column("[~]", width=3, no_wrap=True)
    table.add_column("Conf", width=4, no_wrap=True)
    table.add_column("Destination", max_width=50, overflow="ellipsis")

    for i, e in enumerate(entries, start=1):
        md = e.metadata
        warn = "[~]" if (md.date_ambiguous or md.confidence < 0.7 or e.used_fallback_date) else ""
        if md.invoice_date:
            date_str = md.invoice_date
        else:
            date_str = f"(email: {e.envelope.received_at.date().isoformat()})"
        dest_str = str(e.dest_path) if e.dest_path else "?"
        table.add_row(
            str(i),
            e.envelope.mailbox_name,
            e.envelope.sender_email,
            md.company_normalized or md.company_raw or "Unknown",
            date_str,
            warn,
            f"{md.confidence:.2f}",
            dest_str,
        )
    console.print(table)


def prompt_validation(entries: list[ValidationEntry]) -> ParsedDecision:
    """Render validation table then prompt user for OK/KO decision.

    Guards:
    - Exits with code 3 if stdin is not a TTY (non-interactive pipeline).
    - Re-prompts up to MAX_PROMPT_RETRIES times on invalid input.
    - Exits with code 1 if retries exhausted.
    - Exits with code 3 on Ctrl-C (typer.Abort).

    Args:
        entries: List of ValidationEntry items to display and evaluate.

    Returns:
        ParsedDecision with the user's choice.

    Raises:
        typer.Exit(3): stdin not TTY, or user cancelled (Ctrl-C).
        typer.Exit(1): too many invalid inputs.
    """
    if not sys.stdin.isatty():
        typer.secho(
            "sparkcli: validation requires an interactive terminal. "
            "Use --dry-run for non-interactive runs.",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(3)
    render_table(entries)
    n = len(entries)
    for attempt in range(MAX_PROMPT_RETRIES):
        try:
            raw = typer.prompt("\nDecision [OK / KO <ids> / KO all / cancel]")
        except typer.Abort:
            typer.secho(
                "sparkcli: validation cancelled (Ctrl-C).",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(3) from None
        decision = parse_decision(raw, n)
        if decision is not None:
            return decision
        remaining = MAX_PROMPT_RETRIES - attempt - 1
        typer.secho(
            f"sparkcli: invalid input. Try again ({remaining} retries left).",
            fg=typer.colors.YELLOW,
        )
    typer.secho("sparkcli: too many invalid attempts. Aborting.", fg=typer.colors.RED, err=True)
    raise typer.Exit(1)

"""sparkcli pipeline orchestrator — Phase 2: fetch + filter + download + dedup. No LLM / archive yet."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import typer

from sparkcli import state
from sparkcli.config import MailboxConfig, SparkCliSettings
from sparkcli.mail import HimalayaAdapter, MailAdapter, MailAdapterError

PDF_EXT = ".pdf"


class UnknownMailboxError(ValueError):
    """Raised when --mailbox <name> refers to a name absent from settings.mailboxes."""

    def __init__(self, name: str, available: list[str]) -> None:
        super().__init__(
            f"unknown mailbox '{name}'. configured: {', '.join(available) or '(none)'}"
        )
        self.name = name
        self.available = available


@dataclass
class MailboxRunResult:
    """Per-mailbox pipeline outcome summary."""

    name: str
    envelopes_found: int = 0
    already_processed: int = 0
    new_pdfs_downloaded: int = 0
    duplicate_pdfs_skipped: int = 0
    errors: int = 0


@dataclass
class RunResult:
    """Overall pipeline run outcome."""

    success: bool
    run_id: str
    run_dir: Path
    dry_run: bool
    per_mailbox: list[MailboxRunResult] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def compute_sha256(file_path: Path) -> str:
    """Return SHA-256 hex digest of file contents (streaming, 64 KiB chunks)."""
    h = hashlib.sha256()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def make_run_dir(root: Path | None = None) -> tuple[str, Path]:
    """Create /tmp/sparkcli/<YYYYMMDDTHHMMSS>/ (or under `root` if provided).

    Returns (run_id, path). Microseconds appended if a same-second collision is detected.
    """
    base = root if root is not None else Path("/tmp/sparkcli")
    run_id = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%S")
    run_dir = base / run_id
    if run_dir.exists():
        # Same-second collision (e.g. in tests) — append microseconds
        run_id = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%S%f")
        run_dir = base / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_id, run_dir


def _envelope_dir(run_dir: Path, mailbox_name: str, message_id: str) -> Path:
    """Per-envelope subdir at <run_dir>/<mailbox>/<msg_id_md5_16>/.

    message_id is hashed (md5, first 16 hex) to produce a filesystem-safe stable name.
    """
    safe = hashlib.md5(message_id.encode("utf-8")).hexdigest()[:16]  # noqa: S324
    return run_dir / mailbox_name / safe


def _select_mailboxes(
    settings: SparkCliSettings, mailbox_filter: str | None
) -> list[MailboxConfig]:
    if mailbox_filter is None:
        return list(settings.mailboxes)
    for m in settings.mailboxes:
        if m.name == mailbox_filter:
            return [m]
    raise UnknownMailboxError(mailbox_filter, [m.name for m in settings.mailboxes])


def _build_adapter(settings: SparkCliSettings) -> MailAdapter:
    """Factory — overridden in tests via dependency injection on run_pipeline."""
    return HimalayaAdapter(settings)


def run_pipeline(
    settings: SparkCliSettings,
    *,
    dry_run: bool = False,
    mailbox_filter: str | None = None,
    adapter: MailAdapter | None = None,
    run_dir_root: Path | None = None,
) -> RunResult:
    """Fetch envelopes from configured mailboxes, download PDFs, dedup, optionally persist.

    Pipeline:
      1. Select mailboxes (apply --mailbox filter).
      2. Make run_dir under /tmp/sparkcli/.
      3. For each mailbox:
         a. adapter.list_inbox_envelopes(mailbox)
         b. Filter out envelopes whose message_id is already in state DB (STATE-02).
         c. For each remaining envelope:
            - Create per-envelope subdir.
            - adapter.download_attachments(envelope, subdir).
            - Filter downloaded paths to *.pdf (case-insensitive).
            - For each PDF:
              * compute_sha256
              * if is_duplicate_pdf -> increment duplicate counter, skip
              * if not dry_run -> state.mark_downloaded(message_id, mailbox.name, sha256)
              * increment new_pdfs_downloaded counter (regardless of dry_run)
      4. Print structured summary.
      5. Return RunResult.

    Args:
        adapter: optional injected MailAdapter (tests use a fake; production calls _build_adapter).
        run_dir_root: optional override for /tmp/sparkcli (tests use tmp_path).
        dry_run: if True, never call state.mark_downloaded.
        mailbox_filter: if set, only process that mailbox.

    Raises:
        UnknownMailboxError: mailbox_filter does not match any configured mailbox.
    """
    mailboxes = _select_mailboxes(settings, mailbox_filter)
    resolved_adapter = adapter if adapter is not None else _build_adapter(settings)
    run_id, run_dir = make_run_dir(run_dir_root)

    per_mailbox: list[MailboxRunResult] = []
    global_errors: list[str] = []
    run_success = True

    for mailbox in mailboxes:
        mbres = MailboxRunResult(name=mailbox.name)
        try:
            envelopes = resolved_adapter.list_inbox_envelopes(mailbox)
        except MailAdapterError as exc:
            err = f"[{mailbox.name}] list_inbox_envelopes failed: {exc}"
            global_errors.append(err)
            mbres.errors += 1
            run_success = False
            per_mailbox.append(mbres)
            continue

        mbres.envelopes_found = len(envelopes)
        for envelope in envelopes:
            if state.is_processed(settings.state_db_path, envelope.message_id):
                mbres.already_processed += 1
                continue
            dest = _envelope_dir(run_dir, mailbox.name, envelope.message_id)
            try:
                downloaded = resolved_adapter.download_attachments(envelope, dest)
            except MailAdapterError as exc:
                err = (
                    f"[{mailbox.name}] download failed for envelope "
                    f"{envelope.himalaya_id}: {exc}"
                )
                global_errors.append(err)
                mbres.errors += 1
                continue

            pdfs = [p for p in downloaded if p.suffix.lower() == PDF_EXT and p.is_file()]
            for pdf_path in pdfs:
                sha = compute_sha256(pdf_path)
                if state.is_duplicate_pdf(settings.state_db_path, sha):
                    mbres.duplicate_pdfs_skipped += 1
                    continue
                if not dry_run:
                    state.mark_downloaded(
                        settings.state_db_path,
                        envelope.message_id,
                        mailbox.name,
                        sha,
                    )
                mbres.new_pdfs_downloaded += 1

        per_mailbox.append(mbres)

    _print_summary(run_id, run_dir, dry_run, per_mailbox, global_errors)
    return RunResult(
        success=run_success,
        run_id=run_id,
        run_dir=run_dir,
        dry_run=dry_run,
        per_mailbox=per_mailbox,
        errors=global_errors,
    )


def _print_summary(
    run_id: str,
    run_dir: Path,
    dry_run: bool,
    per_mailbox: list[MailboxRunResult],
    errors: list[str],
) -> None:
    typer.echo("=" * 60)
    typer.echo(f"sparkcli run  run_id={run_id}  dry_run={dry_run}  dir={run_dir}")
    typer.echo("=" * 60)
    for m in per_mailbox:
        typer.echo(
            f"[{m.name}]  envelopes={m.envelopes_found}  "
            f"already_processed={m.already_processed}  "
            f"new_pdfs={m.new_pdfs_downloaded}  "
            f"duplicate_pdfs={m.duplicate_pdfs_skipped}  "
            f"errors={m.errors}"
        )
    if errors:
        typer.secho(
            f"\n{len(errors)} error(s) during run:",
            fg=typer.colors.YELLOW,
            err=True,
        )
        for e in errors:
            typer.secho(f"  {e}", fg=typer.colors.YELLOW, err=True)
    typer.echo("=" * 60)

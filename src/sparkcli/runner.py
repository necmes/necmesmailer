"""sparkcli pipeline orchestrator — Phase 4: fetch + classify + validate + archive."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import typer

from sparkcli import state
from sparkcli.archive import FileArchiver, build_filename
from sparkcli.config import MailboxConfig, SparkCliSettings
from sparkcli.llm import (
    InvoiceMetadata,
    LLMBackend,
    make_llm_backend,
)
from sparkcli.mail import HimalayaAdapter, MailAdapter, MailAdapterError
from sparkcli.mail.types import EmailEnvelope
from sparkcli.pdf import PdfReadError, is_image_only
from sparkcli.ui import ValidationEntry, prompt_validation

PDF_EXT = ".pdf"


class UnknownMailboxError(ValueError):
    """Raised when --mailbox <name> refers to a name absent from settings.mailboxes."""

    def __init__(self, name: str, available: list[str]) -> None:
        super().__init__(
            f"unknown mailbox '{name}'. configured: {', '.join(available) or '(none)'}"
        )
        self.name = name
        self.available = available


class UserCancelledError(Exception):
    """Raised when the user types 'cancel' or Ctrl-C at the validation gate.

    CLI boundary maps to typer.Exit(3).
    """


@dataclass
class MailboxRunResult:
    """Per-mailbox pipeline outcome summary."""

    name: str
    envelopes_found: int = 0
    already_processed: int = 0
    new_pdfs_downloaded: int = 0
    duplicate_pdfs_skipped: int = 0
    errors: int = 0
    # Phase 3 additions (LLM classification + image-only gate)
    unanalyzable: int = 0
    new_pdfs_classified: int = 0
    classified: list["ClassifiedPdf"] = field(default_factory=list)
    # Phase 4 additions
    archived: int = 0
    archive_pending: int = 0
    rejected: int = 0
    file_errors: int = 0


@dataclass
class ClassifiedPdf:
    """One classified PDF entry — used by validation gate and archive flow."""

    mailbox_name: str
    message_id: str
    pdf_path: Path
    metadata: InvoiceMetadata
    envelope: EmailEnvelope  # REQUIRED — needed for Phase 4 archive flow (no default)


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


def _increment(per_mailbox: list[MailboxRunResult], name: str, attr: str) -> None:
    """Find MailboxRunResult by name and increment the given counter attribute."""
    for mbres in per_mailbox:
        if mbres.name == name:
            setattr(mbres, attr, getattr(mbres, attr) + 1)
            return


def _retry_archived_pending(
    settings: SparkCliSettings,
    adapter: MailAdapter,
    dry_run: bool,
) -> tuple[int, int]:
    """Retry archived_pending rows that have budget left (attempts < 5).

    Returns (retried_ok, still_pending).
    Skipped entirely when dry_run is True (DRY-RUN-NEVER-MUTATES).
    """
    if dry_run:
        return (0, 0)
    rows = state.list_archive_pending(settings.state_db_path)
    if not rows:
        return (0, 0)
    typer.echo(f"◆ Retry — {len(rows)} pending archive(s)")
    retried_ok = 0
    still_pending = 0
    # Map mailbox_name → gmail_archive_folder for the retry
    folder_by_mailbox: dict[str, str] = {
        mb.name: mb.gmail_archive_folder for mb in settings.mailboxes
    }
    for row in rows:
        folder = folder_by_mailbox.get(row.mailbox_name, "[Gmail]/All Mail")
        # Reconstruct a minimal envelope sufficient for move_to_archive
        fake_env = EmailEnvelope(
            message_id=row.message_id,
            himalaya_id=row.himalaya_id or "",
            mailbox_name=row.mailbox_name,
            subject="",
            sender_email="",
            received_at=datetime.now(tz=timezone.utc),
        )
        try:
            adapter.move_to_archive(fake_env, folder)
            state.mark_archived(settings.state_db_path, row.message_id)
            retried_ok += 1
            typer.echo(f"  ✓ {row.message_id[:24]}… → archived")
        except MailAdapterError as exc:
            state.mark_archive_pending(settings.state_db_path, row.message_id, str(exc))
            still_pending += 1
            typer.secho(
                f"  ✗ {row.message_id[:24]}… still pending: {exc}",
                fg=typer.colors.YELLOW,
                err=True,
            )
    return retried_ok, still_pending


def run_pipeline(
    settings: SparkCliSettings,
    *,
    dry_run: bool = False,
    mailbox_filter: str | None = None,
    adapter: MailAdapter | None = None,
    run_dir_root: Path | None = None,
    classifier: LLMBackend | None = None,
) -> RunResult:
    """Fetch envelopes from configured mailboxes, download PDFs, dedup, classify, validate, archive.

    CRITICAL PIPELINE ORDER (must not be changed):
      1. classifier.health_check() — LLM pre-flight BEFORE any IMAP work.
      2. Retry pass — AFTER health_check, BEFORE IMAP fetch.
      3. Main mailbox loop — IMAP fetch, classify, validate, archive.

    Args:
        classifier: optional injected LLMBackend (tests use a fake; production calls
            make_llm_backend). health_check() is called once before the mailbox loop.
        adapter: optional injected MailAdapter (tests use a fake; production calls _build_adapter).
        run_dir_root: optional override for /tmp/sparkcli (tests use tmp_path).
        dry_run: if True, never call state mutations, file writes, or Gmail archive.
        mailbox_filter: if set, only process that mailbox.

    Raises:
        UnknownMailboxError: mailbox_filter does not match any configured mailbox.
        LLMBackendError: health_check() failed (Ollama down, model missing, invalid key).
            Raised BEFORE any IMAP work — caller (CLI) maps to typer.Exit(1).
        UserCancelledError: user typed 'cancel' or Ctrl-C at validation gate.
            Caller (CLI) maps to typer.Exit(3).
    """
    # Phase 3: instantiate classifier and run health_check BEFORE any IMAP work.
    # Per success criterion #5: Ollama-down / LLM config error fires before IMAP connection.
    resolved_classifier: LLMBackend = (
        classifier if classifier is not None else make_llm_backend(settings.llm)
    )
    resolved_classifier.health_check()  # raises LLMBackendError on failure → propagates to CLI

    # Build adapter before retry pass (retry pass needs it)
    resolved_adapter = adapter if adapter is not None else _build_adapter(settings)

    # Phase 4 retry pass: AFTER health_check, BEFORE the main IMAP fetch loop
    _retry_archived_pending(settings, resolved_adapter, dry_run)

    mailboxes = _select_mailboxes(settings, mailbox_filter)
    run_id, run_dir = make_run_dir(run_dir_root)

    per_mailbox: list[MailboxRunResult] = []
    global_errors: list[str] = []
    run_success = True

    for mailbox in mailboxes:
        mbres = MailboxRunResult(name=mailbox.name)
        typer.echo(f"◆ Fetch [{mailbox.name}]")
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
        total = len(envelopes)
        typer.echo(f"  [{mailbox.name}] {total} envelope(s) trouvé(s) dans INBOX")

        # Phase A — download attachments
        typer.echo(f"◆ Download [{mailbox.name}]")
        pdfs_to_classify: list[tuple] = []  # (envelope, pdf_path, sha)
        for idx, envelope in enumerate(envelopes, start=1):
            if state.is_processed(settings.state_db_path, envelope.message_id):
                mbres.already_processed += 1
                typer.echo(
                    f"  [{idx}/{total}] {envelope.subject[:50] or '(no subject)':50}  → skip (already processed)"
                )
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
                typer.echo(f"  [{idx}/{total}] {envelope.subject[:50] or '(no subject)':50}  → error")
                continue

            pdfs = [p for p in downloaded if p.suffix.lower() == PDF_EXT and p.is_file()]
            if not pdfs:
                typer.echo(
                    f"  [{idx}/{total}] {envelope.subject[:50] or '(no subject)':50}  → no PDF"
                )
                continue
            typer.echo(
                f"  [{idx}/{total}] {envelope.subject[:50] or '(no subject)':50}  → {len(pdfs)} PDF(s)"
            )
            for pdf_path in pdfs:
                sha = compute_sha256(pdf_path)
                pdfs_to_classify.append((envelope, pdf_path, sha))

        # Phase B — LLM classification (with dedup check at this point so state.db
        # mutations from earlier iterations are visible)
        seen_shas: set[str] = set()
        total_pdfs = len(pdfs_to_classify)
        if total_pdfs:
            typer.echo(f"◆ Classify [{mailbox.name}] — {total_pdfs} PDF(s) à analyser")
        for cidx, (envelope, pdf_path, sha) in enumerate(pdfs_to_classify, start=1):
            remaining = total_pdfs - cidx
            label = f"[{cidx}/{total_pdfs}] {pdf_path.name[:50]}"
            # Dedup: skip if state.db has already seen this SHA, OR if seen this run
            if sha in seen_shas or state.is_duplicate_pdf(settings.state_db_path, sha):
                mbres.duplicate_pdfs_skipped += 1
                typer.echo(f"  {label}  → skip (duplicate PDF)")
                continue
            seen_shas.add(sha)
            typer.echo(f"  {label}  → LLM…  ({remaining} restant)")
            # Defense-in-depth image-only gate (PDF-02 + Success Criterion #3).
            try:
                image_only = is_image_only(pdf_path)
            except PdfReadError:
                # Corrupt or unreadable PDF — treat as unanalyzable, non-fatal.
                image_only = True
            if image_only:
                mbres.unanalyzable += 1
                mbres.new_pdfs_downloaded += 1  # still counts as downloaded
                if not dry_run:
                    state.mark_unanalyzable(
                        settings.state_db_path,
                        envelope.message_id,
                        mailbox.name,
                        sha,
                    )
                typer.echo(f"     → unanalyzable (image-only)")
                continue

            # LLM classification — Phase 3 injection point.
            metadata = resolved_classifier.analyze_invoice(pdf_path)
            if metadata is None:
                # Backend returned None (validation failure / transport error logged).
                # Treat as unanalyzable so the email is not retried on next run.
                mbres.unanalyzable += 1
                mbres.new_pdfs_downloaded += 1
                if not dry_run:
                    state.mark_unanalyzable(
                        settings.state_db_path,
                        envelope.message_id,
                        mailbox.name,
                        sha,
                    )
                typer.echo("     → LLM returned no metadata")
                continue

            # Successfully classified.
            mbres.new_pdfs_downloaded += 1
            mbres.new_pdfs_classified += 1
            mbres.classified.append(
                ClassifiedPdf(
                    mailbox_name=mailbox.name,
                    message_id=envelope.message_id,
                    pdf_path=pdf_path,
                    metadata=metadata,
                    envelope=envelope,  # Phase 4: store envelope for archive flow
                )
            )
            if not dry_run:
                state.mark_classified(
                    settings.state_db_path,
                    envelope.message_id,
                    mailbox.name,
                    sha,
                    metadata,
                    himalaya_id=envelope.himalaya_id,  # Phase 4: store himalaya_id
                )
            doc = metadata.document_type
            company = metadata.company_normalized or metadata.company_raw or "?"
            typer.echo(
                f"     → {doc:10}  {company[:30]}  ({metadata.confidence:.2f})"
            )

        per_mailbox.append(mbres)

    # ◆ Classify summary
    typer.echo("")
    typer.echo("◆ Classify summary")
    for m in per_mailbox:
        typer.echo(
            f"  [{m.name}] classified={m.new_pdfs_classified}  "
            f"unanalyzable={m.unanalyzable}  errors={m.errors}"
        )

    # Phase 4: dry-run exits before validation/archive
    if dry_run:
        typer.echo("◆ Classify (dry-run — skipping validation and archive)")
        _print_summary(run_id, run_dir, dry_run, per_mailbox, global_errors)
        return RunResult(
            success=run_success,
            run_id=run_id,
            run_dir=run_dir,
            dry_run=dry_run,
            per_mailbox=per_mailbox,
            errors=global_errors,
        )

    # Build global entries list for validation
    all_entries: list[ValidationEntry] = []
    mailbox_by_name = {m.name: m for m in mailboxes}
    for mbres in per_mailbox:
        for c in mbres.classified:
            stem, used_fallback = build_filename(c.metadata, c.envelope)
            year = stem[:4]
            dest_dir = settings.output.root / mbres.name / year
            dest_path = dest_dir / f"{stem}.pdf"
            all_entries.append(
                ValidationEntry(
                    envelope=c.envelope,
                    metadata=c.metadata,
                    pdf_path=c.pdf_path,
                    dest_path=dest_path,
                    used_fallback_date=used_fallback,
                )
            )

    if not all_entries:
        typer.echo("✓ Done — no invoices to validate")
        _print_summary(run_id, run_dir, dry_run, per_mailbox, global_errors)
        return RunResult(
            success=run_success,
            run_id=run_id,
            run_dir=run_dir,
            dry_run=dry_run,
            per_mailbox=per_mailbox,
            errors=global_errors,
        )

    # ◆ Validate — interactive gate
    typer.echo("◆ Validate")
    decision = prompt_validation(all_entries)  # may raise typer.Exit(3) on non-TTY / cancel

    if decision.action == "cancel":
        raise UserCancelledError("user cancelled at validation gate")

    # Partition entries into accepted/rejected
    if decision.action == "accept_all":
        accepted = list(all_entries)
        rejected_entries: list[ValidationEntry] = []
    elif decision.action == "reject_all":
        accepted = []
        rejected_entries = list(all_entries)
    else:
        # reject_ids
        accepted = [e for i, e in enumerate(all_entries, 1) if i not in decision.reject_ids]
        rejected_entries = [e for i, e in enumerate(all_entries, 1) if i in decision.reject_ids]

    # Mark rejected entries
    for entry in rejected_entries:
        state.mark_rejected(settings.state_db_path, entry.envelope.message_id)
        _increment(per_mailbox, entry.envelope.mailbox_name, "rejected")

    # ◆ Archive flow — write-then-archive ordering (DONE-02)
    typer.echo(f"◆ Archive — {len(accepted)} file(s)")
    archiver = FileArchiver()
    for entry in accepted:
        mbcfg = mailbox_by_name[entry.envelope.mailbox_name]
        stem, _ = build_filename(entry.metadata, entry.envelope)
        year = stem[:4]
        dest_dir = settings.output.root / entry.envelope.mailbox_name / year
        try:
            final_path = archiver.archive(entry.pdf_path, dest_dir, stem)
        except (OSError, RuntimeError) as exc:
            state.mark_error(settings.state_db_path, entry.envelope.message_id, str(exc))
            typer.secho(
                f"  ✗ file archive failed for {entry.envelope.message_id[:24]}…: {exc}",
                fg=typer.colors.RED,
                err=True,
            )
            _increment(per_mailbox, entry.envelope.mailbox_name, "file_errors")
            continue
        # File on disk — record IMMEDIATELY before Gmail archive (DONE-02 / Pitfall 6)
        state.mark_filed(settings.state_db_path, entry.envelope.message_id, final_path)
        typer.echo(f"  ✓ wrote {final_path}")
        # Gmail archive (after file write succeeds)
        try:
            resolved_adapter.move_to_archive(entry.envelope, mbcfg.gmail_archive_folder)
            state.mark_archived(settings.state_db_path, entry.envelope.message_id)
            _increment(per_mailbox, entry.envelope.mailbox_name, "archived")
        except MailAdapterError as exc:
            state.mark_archive_pending(
                settings.state_db_path, entry.envelope.message_id, str(exc)
            )
            _increment(per_mailbox, entry.envelope.mailbox_name, "archive_pending")
            typer.secho(
                f"  ⚠ Gmail archive failed for {entry.envelope.message_id[:24]}…: {exc} "
                f"(file saved; will retry next run)",
                fg=typer.colors.YELLOW,
                err=True,
            )

    # ✓ Done banner
    n_archived = sum(m.archived for m in per_mailbox)
    n_pending = sum(m.archive_pending for m in per_mailbox)
    n_rejected = sum(m.rejected for m in per_mailbox)
    n_file_err = sum(m.file_errors for m in per_mailbox)
    typer.echo(
        f"✓ Done — {n_archived} archived, {n_rejected} rejected, "
        f"{n_pending} pending retry, {n_file_err} file errors"
    )

    # success = True unless list failures or file errors occurred.
    # archive_pending does NOT flip success (transient, retryable next run).
    run_success = run_success and not any(m.file_errors for m in per_mailbox)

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
            f"classified={m.new_pdfs_classified}  "
            f"unanalyzable={m.unanalyzable}  "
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

"""sparkcli pipeline orchestrator — Phase 3: fetch + filter + download + dedup + LLM classify."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import typer

from sparkcli import state
from sparkcli.config import MailboxConfig, SparkCliSettings
from sparkcli.llm import (
    InvoiceMetadata,
    LLMBackend,
    LLMBackendError,
    make_llm_backend,
)
from sparkcli.mail import HimalayaAdapter, MailAdapter, MailAdapterError
from sparkcli.pdf import PdfReadError, is_image_only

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
    # Phase 3 additions (LLM classification + image-only gate)
    unanalyzable: int = 0
    new_pdfs_classified: int = 0
    classified: list["ClassifiedPdf"] = field(default_factory=list)


@dataclass
class ClassifiedPdf:
    """One classified PDF entry — used by CLI dry-run table renderer."""

    mailbox_name: str
    message_id: str
    pdf_path: Path
    metadata: InvoiceMetadata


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
    classifier: LLMBackend | None = None,
) -> RunResult:
    """Fetch envelopes from configured mailboxes, download PDFs, dedup, classify, persist.

    Pipeline:
      0. Instantiate LLM classifier and run health_check BEFORE any IMAP work.
         (LLM-05 / Success Criterion #5: Ollama-down error fires before IMAP connection.)
      1. Select mailboxes (apply --mailbox filter).
      2. Build mail adapter (no network call yet).
      3. Make run_dir under /tmp/sparkcli/.
      4. For each mailbox:
         a. adapter.list_inbox_envelopes(mailbox)
         b. Filter out envelopes whose message_id is already in state DB (STATE-02).
         c. For each remaining envelope:
            - Create per-envelope subdir.
            - adapter.download_attachments(envelope, subdir).
            - Filter downloaded paths to *.pdf (case-insensitive).
            - For each PDF:
              * compute_sha256
              * if is_duplicate_pdf -> increment duplicate counter, skip
              * if is_image_only -> increment unanalyzable, persist via mark_unanalyzable
              * classifier.analyze_invoice(pdf_path) -> metadata or None
              * if metadata is None -> increment unanalyzable, persist via mark_unanalyzable
              * else: increment new_pdfs_classified, append to classified list
              * if not dry_run -> state.mark_classified(...)
      5. Print structured summary.
      6. Return RunResult.

    Args:
        classifier: optional injected LLMBackend (tests use a fake; production calls
            make_llm_backend). health_check() is called once before the mailbox loop.
        adapter: optional injected MailAdapter (tests use a fake; production calls _build_adapter).
        run_dir_root: optional override for /tmp/sparkcli (tests use tmp_path).
        dry_run: if True, never call state.mark_classified / mark_unanalyzable.
        mailbox_filter: if set, only process that mailbox.

    Raises:
        UnknownMailboxError: mailbox_filter does not match any configured mailbox.
        LLMBackendError: health_check() failed (Ollama down, model missing, invalid key).
            Raised BEFORE any IMAP work — caller (CLI) maps to typer.Exit(1).
    """
    # Phase 3: instantiate classifier and run health_check BEFORE any IMAP work.
    # Per success criterion #5: Ollama-down / LLM config error fires before IMAP connection.
    resolved_classifier: LLMBackend = (
        classifier if classifier is not None else make_llm_backend(settings.llm)
    )
    resolved_classifier.health_check()  # raises LLMBackendError on failure → propagates to CLI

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

                # Defense-in-depth image-only gate (PDF-02 + Success Criterion #3).
                # Ollama backend also gates; this runner-level check ensures correctness
                # even with a future backend that doesn't pre-screen.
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
                    )
                )
                if not dry_run:
                    state.mark_classified(
                        settings.state_db_path,
                        envelope.message_id,
                        mailbox.name,
                        sha,
                        metadata,
                    )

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

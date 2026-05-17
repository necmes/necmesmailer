"""Interactive TUI to triage Gmail INBOX emails and archive selected ones via Himalaya.

Built on prompt_toolkit for full control:
- Fixed configurable viewport (`triage.viewport_rows` in config.toml or `--rows` flag)
- Smooth scrolling within viewport when items > viewport
- Custom keybinds for r=refresh and q=quit

Lighter than `sparkcli run` — no LLM classification, no PDF download.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
import zipfile
from collections.abc import Callable

import html2text
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

# Max concurrent Himalaya subprocesses. Gmail allows ~15 IMAP connections per account.
# Both pools set to 10 — near the safe ceiling. Mutating ops (archive/move) and read ops
# (message read for attachment count) both benefit from the higher concurrency.
PARALLEL_WORKERS = 10
READ_WORKERS = 10

# Plan 05-03 — Pennylane bulk-push pool (D-20).
# Fallback default if settings.pennylane.bulk_push_workers is unavailable.
PUSH_WORKERS_FALLBACK = 4
# Hard cap regardless of TOML config (T-05-03-03 — Pennylane rate limit is
# 25 req / 5s; we never exceed the rate-limit even if user sets a huge value).
PUSH_WORKERS_CAP = 25

# Defense-in-depth (T-05-03-02): strip any "Bearer <token>" substring from sink
# error messages before they reach the TUI status bar. The adapter already
# sanitizes — this is the second line of defense at the TUI layer.
_BEARER_RE = re.compile(r"Bearer [A-Za-z0-9_.\-]+")

import typer
from prompt_toolkit import Application
from prompt_toolkit import prompt as pt_prompt
from prompt_toolkit.completion import PathCompleter
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    Float,
    FloatContainer,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style

from sparkcli.config import MailboxConfig, SparkCliSettings
from sparkcli.mail import EmailEnvelope, MailAdapterError
from sparkcli.mail.himalaya import HimalayaAdapter
from sparkcli.sink import NoopSinkAdapter, make_sink  # noqa: E402

TriageAction = Literal["archive", "refresh", "quit"]


@dataclass
class TriageResult:
    action: TriageAction
    selected: list[int] = field(default_factory=list)


def _sanitize_for_filename(s: str) -> str:
    """Strip filesystem-illegal chars from a string, NFC-normalize, cap length.

    Replaces `/ \\ : * ? " < > |` with `_`, collapses whitespace, strips trailing
    dots/spaces (Windows-safe), caps at 60 chars. Returns "unknown" if empty.
    """
    s = unicodedata.normalize("NFC", s)
    s = re.sub(r"[/\\:*?\"<>|]+", "_", s)
    s = re.sub(r"\s+", " ", s).strip().strip(".")
    return s[:60] or "unknown"


def _build_dl_filename(env: EmailEnvelope, original: str) -> str:
    """Compute the final filename: '<YYYY-MM-DD> <sender or domain><ext>'.

    Sender resolution order:
    1. `env.sender_name` if present and non-empty.
    2. Domain part of `env.sender_email` (after `@`).
    3. Full `sender_email` if no `@`.
    4. "unknown".
    """
    date_str = (
        env.received_at.strftime("%Y-%m-%d") if env.received_at else "unknown-date"
    )
    name = (env.sender_name or "").strip()
    if not name:
        email = env.sender_email or ""
        name = email.split("@")[-1] if "@" in email else email
    safe = _sanitize_for_filename(name) if name else "unknown"
    ext = Path(original).suffix
    return f"{date_str} {safe}{ext}"


def _rename_downloaded(env: EmailEnvelope, files: list[Path]) -> list[Path]:
    """Rename each path to the date+sender pattern. Collision-safe with `-2`, `-3` suffix.

    Skips files whose new name equals the current name (already correct) and files that
    no longer exist on disk (defensive — should not happen).
    """
    out: list[Path] = []
    for src in files:
        if not src.exists():
            continue
        target_name = _build_dl_filename(env, src.name)
        dest = src.with_name(target_name)
        if dest == src:
            out.append(src)
            continue
        stem = Path(target_name).stem
        ext = Path(target_name).suffix
        i = 2
        while dest.exists():
            dest = src.with_name(f"{stem}-{i}{ext}")
            i += 1
        src.rename(dest)
        out.append(dest)
    return out


# Module-level html2text converter — created once, body_width=0 disables wrapping (the
# TUI has its own viewport scroll).
_HTML2TEXT = html2text.HTML2Text()
_HTML2TEXT.body_width = 0
_HTML2TEXT.ignore_images = True
_HTML2TEXT.ignore_emphasis = False
_HTML2TEXT.ignore_links = False
_HTML2TEXT.unicode_snob = True
_HTML2TEXT.single_line_break = True

_HTML_MARKER_RE = re.compile(
    r"<(?:html|body|div|p|br|table|tr|td|span|a|img|h[1-6]|ul|ol|li|head|meta)\b",
    re.IGNORECASE,
)


def _render_body(body: str) -> str:
    """Convert HTML email body to readable plain text. Pass plain-text bodies through.

    Himalaya returns headers + body (plain-text part when multipart, raw HTML when the
    mail is HTML-only). HTML-only mails render as raw tags in the TUI — convert them
    via html2text to a markdown-ish form readable inline.

    Detection: presence of common HTML opening tags. False positives on plain-text with
    `<div>` mentions are acceptable (html2text on a plain string is a near no-op).
    """
    if not body:
        return body
    if not _HTML_MARKER_RE.search(body):
        return body
    try:
        converted = _HTML2TEXT.handle(body)
    except Exception:  # noqa: BLE001 — html2text edge cases shouldn't crash the TUI
        return body
    # Collapse runs of 3+ blank lines down to 2 (html2text loves them)
    converted = re.sub(r"\n{3,}", "\n\n", converted).strip()
    return converted or body


def _download_and_rename(
    adapter: HimalayaAdapter, env: EmailEnvelope, dest: Path
) -> list[Path]:
    """Download PJ then rename newly-written files. Returns the renamed paths.

    Snapshots `dest` before download to identify which files are new (the adapter's
    `download_attachments` returns *all* files in dest, not only just-written ones).
    """
    before = {p for p in dest.iterdir() if p.is_file()} if dest.exists() else set()
    all_files = adapter.download_attachments(env, dest)
    new_files = [p for p in all_files if p not in before]
    return _rename_downloaded(env, new_files)


def _download_pdf_or_pending_zip(
    adapter: HimalayaAdapter, env: EmailEnvelope, dest: Path
) -> tuple[list[Path], list[Path]]:
    """First-pass DL: keep renamed PDFs. If no PDF but ZIP(s) present, return ZIPs pending.

    Returns `(renamed_pdfs, pending_zips)`:
    - When PDF found: renamed PDF paths, empty pending list. Non-PDF new files deleted.
    - When no PDF but ZIP(s): empty PDF list, ZIPs kept on disk awaiting user decision.
      Other non-PDF non-ZIP new files deleted.
    - When neither: empty lists. All new files deleted.
    """
    before = {p for p in dest.iterdir() if p.is_file()} if dest.exists() else set()
    all_files = adapter.download_attachments(env, dest)
    new_files = [p for p in all_files if p not in before]
    pdfs = [p for p in new_files if p.suffix.lower() == ".pdf"]
    zips = [p for p in new_files if p.suffix.lower() == ".zip"]
    others = [p for p in new_files if p.suffix.lower() not in (".pdf", ".zip")]

    if pdfs:
        for p in zips + others:
            try:
                p.unlink()
            except OSError:
                pass
        return _rename_downloaded(env, pdfs), []

    # No PDF — delete others, keep zips for user decision
    for p in others:
        try:
            p.unlink()
        except OSError:
            pass
    return [], zips


def _extract_and_delete_zips(
    env: EmailEnvelope, zips: list[Path], dest: Path
) -> list[Path]:
    """Extract each ZIP into `dest` (flatten member names), delete ZIP, rename results.

    Path-traversal-safe: every member is reduced to `Path(member).name` so nested paths,
    `..` segments, and absolute paths all collapse to a single basename inside `dest`.
    Collisions append `-2`, `-3`. Failed extracts leave the ZIP on disk untouched.
    """
    extracted: list[Path] = []
    for z in zips:
        try:
            with zipfile.ZipFile(z) as zf:
                for member in zf.namelist():
                    if member.endswith("/"):
                        continue
                    safe_name = Path(member).name
                    if not safe_name:
                        continue
                    target = dest / safe_name
                    stem = Path(safe_name).stem
                    ext = Path(safe_name).suffix
                    i = 2
                    while target.exists():
                        target = dest / f"{stem}-{i}{ext}"
                        i += 1
                    with zf.open(member) as src, open(target, "wb") as out:
                        out.write(src.read())
                    extracted.append(target)
        except (zipfile.BadZipFile, OSError):
            continue  # leave the bad zip on disk for user inspection
        try:
            z.unlink()
        except OSError:
            pass
    return _rename_downloaded(env, extracted)


def _download_remaining(
    adapter: HimalayaAdapter, env: EmailEnvelope, dest: Path
) -> list[Path]:
    """Second-pass download: keep non-PDF PJs, delete any re-downloaded PDFs (duplicates).

    Use case: user pressed `d` once (got PDFs only) and presses `d` again. We re-invoke
    Himalaya (no choice — no per-file CLI selector) and discard re-downloaded PDFs since
    they're duplicates of the already-renamed ones from the first pass.
    """
    before = {p for p in dest.iterdir() if p.is_file()} if dest.exists() else set()
    all_files = adapter.download_attachments(env, dest)
    new_files = [p for p in all_files if p not in before]
    non_pdfs = [p for p in new_files if p.suffix.lower() != ".pdf"]
    for p in new_files:
        if p.suffix.lower() == ".pdf":
            try:
                p.unlink()
            except OSError:
                pass
    return _rename_downloaded(env, non_pdfs)


def _format_envelope(
    env: EmailEnvelope, *, downloaded: bool = False, pushed: bool = False
) -> str:
    """One-line label for an envelope: subject | PJ count | sender | date.

    PJ field width is fixed at 4 *visual* cells. `📎` renders as 2 cells in most
    terminals but counts as 1 in `len()`, so Python f-string padding (`{pj:<5}`)
    would misalign rows that have/lack the emoji. Build the field by hand:
    - pushed:      "✅✅"       (2 emoji × 2 cells = 4 cells) — strongest signal (D-18)
    - downloaded:  "✅  "       (2 + 2 = 4 cells)
    - no PJ:       "    "       (4 spaces)
    - unknown:     " ?  "       (4 cells)
    - 1 digit:     "📎N "       (2 + 1 + 1 = 4 cells)
    - 2 digits:    "📎NN"       (2 + 2 = 4 cells)
    """
    date_str = env.received_at.strftime("%m-%d %H:%M") if env.received_at else "?"
    sender = (env.sender_email or "?").split("@")[0]
    subj = (env.subject or "(no subject)").replace("\n", " ").replace("\r", " ")
    # D-18: pushed is the strongest signal — check BEFORE downloaded. Pushed implies
    # downloaded (push always after a successful d), so even if downloaded=False was
    # passed defensively, render the double-check.
    if pushed:
        pj = "✅✅"
    elif downloaded:
        pj = "✅  "
    elif env.attachment_count is None:
        pj = " ?  "
    elif env.attachment_count == 0:
        pj = "    "
    elif env.attachment_count < 10:
        pj = f"📎{env.attachment_count} "
    else:
        pj = f"📎{min(env.attachment_count, 99):02d}"
    return f"{subj[:55]:<55}  {pj}  {sender[:18]:<18}  {date_str}"


def _populate_attachment_counts(
    adapter: HimalayaAdapter, envelopes: list[EmailEnvelope]
) -> None:
    """Fill EmailEnvelope.attachment_count via Himalaya message read in parallel.

    Pool of `READ_WORKERS` worker threads (read-only IMAP FETCH, safe to push higher
    than mutating ops). ~2.5× faster than the previous 4-worker pool.
    """
    n = len(envelopes)
    done = 0
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        futures = {
            pool.submit(adapter.count_attachments, env): env for env in envelopes
        }
        for fut in as_completed(futures):
            env = futures[fut]
            try:
                env.attachment_count = fut.result()
            except Exception:  # noqa: BLE001 — best-effort, default to 0
                env.attachment_count = 0
            done += 1
            typer.echo(f"  Counting attachments {done}/{n}…\r", nl=False)
    typer.echo(" " * 60 + "\r", nl=False)


def _fetch_envelopes(
    adapter: HimalayaAdapter, mailbox: MailboxConfig
) -> list[EmailEnvelope]:
    """Fetch INBOX envelopes for the given mailbox. Returns empty list on error (logged)."""
    try:
        return adapter.list_inbox_envelopes(mailbox)
    except MailAdapterError as exc:
        typer.secho(
            f"sparkcli: fetch failed for '{mailbox.name}': {exc}",
            fg=typer.colors.RED,
            err=True,
        )
        return []


# ---------------------------------------------------------------------------
# Plan 05-03 — Pennylane push helpers (extracted for unit-testability)
# ---------------------------------------------------------------------------


def _sanitize_sink_error(text: str) -> str:
    """Strip any 'Bearer <token>' substring from sink error messages (T-05-03-02).

    Adapter is the primary line of sanitization; this is defense-in-depth at the
    TUI layer so a bug in the adapter can never leak a token into the status bar.
    """
    return _BEARER_RE.sub("Bearer <redacted>", text or "")[:200]


def _reindex_pushed_done(pushed_done: set[int], *, deleted_idx: int) -> set[int]:
    """Reindex the pushed_done set after an `e` delete (T-05-03-04).

    Identical math to the existing pdf_done / selected reindex blocks: drop the
    deleted index, shift any higher indices down by 1.
    """
    out = {s for s in pushed_done if s != deleted_idx}
    return {s if s < deleted_idx else s - 1 for s in out}


def _handle_p_keypress(
    *,
    on_push_current: Callable[[int, bool], tuple[bool, str]] | None,
    on_download_current: Callable[[int, bool], tuple[bool, str, list[str] | None]]
    | None,
    idx: int,
    selected: set[int],
    pdf_done: set[int],
    pushed_done: set[int],
    bulk_pool_workers: int,
) -> tuple[str, set[int]]:
    """Compute the (status_message, new_pushed_done) for a `p` keypress.

    Extracted from the prompt_toolkit keybind so it is unit-testable without a
    TTY. Pure: takes the menu's current state by value, returns the new state.

    Decision tree (in order):
    - on_push_current is None              → D-11 "✗ Pennylane non configuré …"
    - selected non-empty                   → D-03 bulk path (pool-parallel)
    - idx in pushed_done                   → D-07 "✓ déjà envoyé Pennylane"
    - idx not in pdf_done                  → D-02 auto-DL then push (single)
    - default                              → single push
    """
    new_pushed_done = set(pushed_done)

    # D-11: no callback wired (NoopSinkAdapter mailbox)
    if on_push_current is None:
        return "✗ Pennylane non configuré pour cette boîte", new_pushed_done

    # D-03: bulk path — selected non-empty
    if selected:
        targets = sorted(selected)
        total = len(targets)

        def _safe_push_then_dl(row_idx: int) -> tuple[int, bool, str]:
            """Auto-DL (if needed) then push for one bulk row. Returns (idx, ok, msg)."""
            # If not yet downloaded, attempt DL first (D-02 for bulk).
            if row_idx not in pdf_done and on_download_current is not None:
                try:
                    ok_dl, info_dl, pending = on_download_current(row_idx, True)
                except Exception as exc:  # noqa: BLE001
                    return row_idx, False, f"erreur DL: {exc}"
                if pending:
                    return row_idx, False, "ZIP en attente"
                if not ok_dl:
                    return row_idx, False, f"DL: {info_dl}"
            # Push
            try:
                ok_p, info_p = on_push_current(row_idx, True)
            except Exception as exc:  # noqa: BLE001
                return row_idx, False, f"erreur push: {exc}"
            return row_idx, ok_p, info_p

        # T-05-03-03: hard cap pool size regardless of TOML config.
        workers = max(1, min(bulk_pool_workers, PUSH_WORKERS_CAP))
        ok_count = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futures = {ex.submit(_safe_push_then_dl, t): t for t in targets}
            for fut in as_completed(futures):
                try:
                    row_idx, ok, _info = fut.result()
                except Exception:  # noqa: BLE001
                    continue
                if ok:
                    ok_count += 1
                    new_pushed_done.add(row_idx)
        if ok_count == total:
            return f"✓ Pennylane: {ok_count}/{total} envoyés", new_pushed_done
        return (
            f"⚠ Pennylane: {ok_count}/{total} envoyés, {total - ok_count} échec",
            new_pushed_done,
        )

    # D-07: already pushed this session — no-op
    if idx in pushed_done:
        return "✓ déjà envoyé Pennylane", new_pushed_done

    # D-02: auto-DL if not yet downloaded
    if idx not in pdf_done and on_download_current is not None:
        try:
            ok_dl, info_dl, pending = on_download_current(idx, False)
        except Exception as exc:  # noqa: BLE001
            return f"✗ erreur DL: {exc}", new_pushed_done
        if pending:
            # Surface a clear message — user must resolve ZIP confirm before push
            return "ZIP détecté — confirmer (y/n) avant push", new_pushed_done
        if not ok_dl:
            return f"✗ DL avant push: {info_dl}", new_pushed_done

    # Single push
    try:
        ok, info = on_push_current(idx, False)
    except Exception as exc:  # noqa: BLE001
        return f"✗ erreur push: {exc}", new_pushed_done
    if ok:
        new_pushed_done.add(idx)
        msg = f"✓ Pennylane: {info}" if info else "✓ Pennylane envoyé"
        return msg, new_pushed_done
    return f"✗ Pennylane: {info}", new_pushed_done


def _handle_e_keypress(
    *,
    on_act_current: Callable[[int], bool] | None,
    selected: set[int],
    pdf_done: set[int],
    pushed_done: set[int],
) -> tuple[str | None, list[int], set[int], set[int]]:
    """Compute the bulk-archive result for `e` with non-empty selection (TUI-04).

    Mirror of `_handle_p_keypress` for the archive verb. Pure: takes menu state
    by value, returns the new state. Extracted so the bulk dispatch logic is
    unit-testable without a TTY.

    Returns ``(status_msg, deleted_indices_in_reverse, new_pdf_done, new_pushed_done)``:

    - ``status_msg is None`` ⇒ "fall through to single-row code" (selected was
      empty OR no callback wired — caller handles).
    - ``status_msg is str`` ⇒ bulk path ran; caller applies the deletions to its
      ``items`` list in the ORDER given (reverse — highest idx first) so lower
      indices stay stable.
    - ``deleted_indices_in_reverse`` is sorted DESC. Empty when no row succeeded.
    - ``new_pdf_done`` / ``new_pushed_done`` already reflect the shift-by-N math
      for the deletions; caller assigns them verbatim.

    Pool: ThreadPoolExecutor(max_workers=PARALLEL_WORKERS=10) — same pool size
    as the existing enter-flow archive. Per-row exception isolation
    (T-05.1-01-02): a callback raising MailAdapterError marks that row as
    failed but does NOT abort the pool.

    Defense against T-05.1-01-01 silent-delete: failed rows are NOT in the
    deletion list. Caller must verify that ``items``/``envelopes`` mutations
    match the returned ``deleted_indices_in_reverse`` only.
    """
    if not selected or on_act_current is None:
        return None, [], set(pdf_done), set(pushed_done)

    targets = sorted(selected)  # TUI-04 — only iterate the selection
    total = len(targets)
    successes: list[int] = []

    def _archive_one(row_idx: int) -> tuple[int, bool]:
        try:
            ok = on_act_current(row_idx)
        except Exception:  # noqa: BLE001 — surface as failure, don't abort pool
            return row_idx, False
        return row_idx, ok

    with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as ex:
        futures = {ex.submit(_archive_one, t): t for t in targets}
        for fut in as_completed(futures):
            try:
                idx, ok = fut.result()
            except Exception:  # noqa: BLE001
                continue
            if ok:
                successes.append(idx)

    # T-05.1-01-01: reverse-order delete keeps lower indices stable.
    deleted_desc = sorted(successes, reverse=True)
    new_pdf_done = set(pdf_done)
    new_pushed_done = set(pushed_done)
    for d in deleted_desc:
        new_pdf_done.discard(d)
        new_pdf_done = {s if s < d else s - 1 for s in new_pdf_done}
        new_pushed_done = _reindex_pushed_done(new_pushed_done, deleted_idx=d)

    ok_count = len(successes)
    if ok_count == total:
        msg = f"✓ Archive: {ok_count}/{total}"
    else:
        msg = f"⚠ Archive: {ok_count}/{total} ({total - ok_count} échec)"
    return msg, deleted_desc, new_pdf_done, new_pushed_done


def _handle_d_keypress(
    *,
    on_download_current: Callable[[int, bool], tuple[bool, str, list[str] | None]]
    | None,
    selected: set[int],
    pdf_done: set[int],
) -> tuple[str | None, list[int], int | None, list[str], list[tuple[int, list[str]]]]:
    """Compute the bulk-download result for `d` with non-empty selection (TUI-05/06).

    Mirror of `_handle_p_keypress` / `_handle_e_keypress` for the download verb.
    Pure: takes menu state by value, returns the new state.

    Returns ``(status_msg, newly_downloaded, pending_zip_row, pending_zip_names,
               remaining_zip)``:

    - ``status_msg is None`` ⇒ fall through to single-row code (selected empty
      OR callback unwired).
    - ``newly_downloaded``: list of indices the caller should add to
      ``pdf_done``. The on_download_current callback ALREADY updates
      items[idx] internally via the closures in `triage_mailbox._download_current`
      / `grab_mailbox._download_current`, so no further re-render is needed.
    - ``pending_zip_row``: if not None, caller must surface the existing
      single-row ZIP-confirm popup for THIS index. Set
      ``confirm_zip_idx = pending_zip_row``; ``confirm_zip_names[:] = pending_zip_names``.
    - ``remaining_zip``: list of ``(idx, cached_zip_names)`` tuples for rows
      that ALSO have ZIPs waiting AFTER the first one. The caller stashes the
      tuple list into ``_bulk_dl_remaining: list[tuple[int, list[str]]]`` so the
      `y` / `escape` / `q` handlers can pop and reuse the cached names — NO
      re-fetch via ``on_download_current`` at resume time (plan-check Finding 2
      fix — avoids re-issuing IMAP FETCH per queued row).

    Two-press semantics (mirrors single-row `d·d`):
    - If ``selected ⊆ pdf_done`` (every selected row is already PDF-downloaded):
      call ``on_download_current(idx, True)`` for each (the "remaining" path).
    - Otherwise: call ``on_download_current(idx, False)`` for each idx NOT in
      pdf_done (PDF-only first-press); skip rows already in pdf_done as no-ops.

    Pool: ThreadPoolExecutor(max_workers=READ_WORKERS=10), read-only IMAP FETCH
    (same pool size as the existing `_populate_attachment_counts` pool).
    Per-row exception isolation (T-05.1-01-02): a callback raising is counted
    as failure but does NOT abort the pool.

    Status format (plan-check Finding 4):
    - Denominator = len(work) (the slice the pool actually processed),
      NOT len(selected). Rows skipped because already in pdf_done show in the
      extras clause as "(N déjà fait)". Example:
      selected={0,1,2} + pdf_done={1} → work=[0,2] → "✓ DL: 2/2 (1 déjà fait)".
    """
    if not selected or on_download_current is None:
        return None, [], None, [], []

    targets = sorted(selected)
    # TUI-05 two-press: when every selected idx is already in pdf_done, switch
    # to full=True ("remaining" path — non-PDF attachments).
    full_mode = all(t in pdf_done for t in targets)
    if full_mode:
        work = list(targets)
        already_done_count = 0
    else:
        work = [t for t in targets if t not in pdf_done]
        already_done_count = len(targets) - len(work)

    successes: list[int] = []
    failures: list[int] = []
    zip_pending: list[tuple[int, list[str]]] = []  # (idx, cached_names)

    def _dl_one(row_idx: int) -> tuple[int, bool, list[str] | None]:
        try:
            ok, _info, pending = on_download_current(row_idx, full_mode)
        except Exception:  # noqa: BLE001 — surface as failure, don't abort pool
            return row_idx, False, None
        return row_idx, ok, pending

    with ThreadPoolExecutor(max_workers=READ_WORKERS) as ex:
        futures = {ex.submit(_dl_one, t): t for t in work}
        for fut in as_completed(futures):
            try:
                idx, ok, pending = fut.result()
            except Exception:  # noqa: BLE001
                continue
            if pending:
                zip_pending.append((idx, pending))
                continue
            if ok:
                successes.append(idx)
            else:
                failures.append(idx)

    # TUI-06: surface the FIRST pending ZIP (sorted by idx) to the popup;
    # queue the rest (F2 — list[tuple[int, list[str]]] so the resume handlers
    # reuse cached names directly, NO IMAP re-fetch).
    zip_pending.sort(key=lambda x: x[0])
    pending_zip_row: int | None = None
    pending_zip_names: list[str] = []
    remaining_zip: list[tuple[int, list[str]]] = []
    if zip_pending:
        pending_zip_row, pending_zip_names = zip_pending[0]
        remaining_zip = list(zip_pending[1:])

    # F4 — denominator locked to len(work). Example commented inline:
    # selected={0,1,2}+pdf_done={1}→work=[0,2]→"✓ DL: 2/2 (1 déjà fait)".
    ok_count = len(successes)
    fail_count = len(failures)
    zip_count = len(zip_pending)
    total = len(work)
    verb = "DL all" if full_mode else "DL"
    extras: list[str] = []
    if already_done_count and not full_mode:
        extras.append(f"{already_done_count} déjà fait")
    if zip_count:
        extras.append(f"{zip_count} ZIP en attente")
    if fail_count:
        extras.append(f"{fail_count} échec")
    extras_str = f" ({', '.join(extras)})" if extras else ""
    if fail_count > 0:
        msg = f"⚠ {verb}: {ok_count}/{total}{extras_str}"
    else:
        msg = f"✓ {verb}: {ok_count}/{total}{extras_str}"

    return msg, successes, pending_zip_row, pending_zip_names, remaining_zip


def _make_push_current(
    *,
    sink,  # InvoiceSinkAdapter
    db_path: Path | None,
    envelopes_by_idx: list[EmailEnvelope],
    output_root: Path,
    mailbox_name: str,
) -> Callable[[int, bool], tuple[bool, str]]:
    """Build the `_push_current(idx, is_bulk)` closure for triage_mailbox / grab_mailbox.

    Encapsulates (T-05-03-01 D-06 idempotence; T-05-03-02 Bearer-strip;
    D-04 ZIP-origin compat; D-05 PDF-only guard; partial-failure persistence).

    Returns ``(ok, message)`` — never raises. Caller (the `p` keybind) maps
    ``message`` directly into the status bar.
    """
    # Lazy import to avoid circular dependency surfaces (state.py is heavy).
    from sparkcli import state as _state

    def _push_current(idx: int, is_bulk: bool) -> tuple[bool, str]:
        env = envelopes_by_idx[idx]
        # D-04 — PDF path resolution: same canonical path as direct-DL OR ZIP-extract.
        # `<output_root>/<mailbox.name>/<YYYY-MM-DD> <sender>.pdf`.
        # Note: `_build_dl_filename(env, "x.pdf")` returns `"<date> <sender>.pdf"` —
        # it takes the EXTENSION from the original-filename argument, so we pass
        # a dummy ".pdf"-extension filename to force the right suffix.
        pdf_filename = _build_dl_filename(env, "x.pdf")  # D-04
        pdf_path = output_root / mailbox_name / pdf_filename

        # D-05 guard — only `.pdf` is pushed. Refuses cleanly instead of letting
        # Pennylane 4xx on unsupported file types. Plan-check Finding 1.
        if pdf_path.suffix.lower() != ".pdf":
            return False, "type non supporté (PDF uniquement — D-05)"

        # PDF must exist on disk (set up by a prior `d` or ZIP extract)
        if not pdf_path.exists():
            return False, "PDF introuvable sur disque"

        # D-06 idempotence check — message_id OR pdf_sha256 (cross-mail dedup)
        # The SHA-256 is computed from the on-disk PDF (not stored on EmailEnvelope).
        if db_path is not None:
            try:
                pdf_bytes = pdf_path.read_bytes()
                pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
            except OSError:
                pdf_sha = None
            try:
                if _state.is_pushed_pennylane(
                    db_path,
                    message_id=env.message_id,
                    pdf_sha256=pdf_sha,
                ):
                    return True, "déjà envoyé"
            except Exception:  # noqa: BLE001 — state.db read should NEVER crash TUI
                pass

        # Call sink — best-effort metadata derived from the envelope
        company_name = env.sender_name or (
            env.sender_email.split("@")[0] if env.sender_email else None
        )
        invoice_date_str = (
            env.received_at.date().isoformat() if env.received_at else None
        )
        try:
            # PennylaneSinkAdapter.push accepts optional company_name + invoice_date
            # kwargs. NoopSinkAdapter.push ignores them. We pass them when present
            # — the adapter is the only place that knows what to do with them.
            try:
                result = sink.push(
                    pdf_path,
                    message_id=env.message_id,
                    company_name=company_name,
                    invoice_date=invoice_date_str,
                )
            except TypeError:
                # Fallback for sinks (e.g. NoopSinkAdapter) that don't accept the
                # optional Pennylane kwargs.
                result = sink.push(pdf_path, message_id=env.message_id)
        except FileNotFoundError:
            return False, "PDF introuvable sur disque"
        except Exception as exc:  # noqa: BLE001
            return False, _sanitize_sink_error(f"erreur sink: {exc}")

        # On success — persist via mark_pushed_pennylane (full success)
        # or mark_pushed_pennylane_pending (partial step-1 success).
        if (
            result.ok
            and result.attachment_id
            and result.invoice_id
            and db_path is not None
        ):
            try:
                _state.mark_pushed_pennylane(
                    db_path,
                    env.message_id,
                    int(result.attachment_id),
                    int(result.invoice_id),
                )
            except Exception:  # noqa: BLE001 — persistence failure shouldn't lose UI
                pass
            return True, ""

        if result.ok:
            # Ok=True but missing ids — still treated as success for the TUI
            return True, ""

        # Failure — persist the partial attachment_id if present
        if result.attachment_id and db_path is not None:
            try:
                _state.mark_pushed_pennylane_pending(
                    db_path,
                    env.message_id,
                    int(result.attachment_id),
                    result.error or "step 2 failed",
                )
            except Exception:  # noqa: BLE001
                pass

        err = result.error or "erreur inconnue"
        return False, _sanitize_sink_error(err)

    return _push_current


def _run_triage_menu(
    items: list[str],
    title_text: str,
    viewport_rows: int,
    on_act_current: Callable[[int], bool] | None = None,
    on_read_current: Callable[[int], str | None] | None = None,
    on_download_current: Callable[[int, bool], tuple[bool, str, list[str] | None]]
    | None = None,
    on_zip_confirm: Callable[[int, bool], tuple[bool, str]] | None = None,
    on_push_current: Callable[[int, bool], tuple[bool, str]] | None = None,
    bulk_push_workers: int = PUSH_WORKERS_FALLBACK,
) -> TriageResult:
    """Run the prompt_toolkit TUI and return the user's action.

    Modes:
    - "list": item list with multi-select, archive, refresh.
    - "read": full body of the email under cursor — scrollable, supports
      `d` (download attachments) and `e` (archive + back to list).

    State (list mode):
    - cursor: current highlighted index
    - offset: top visible item index (scroll position)
    - selected: indices of checked items
    - `items` is mutated in-place when `e` (act on current) succeeds: the row is
      removed. Caller must keep its parallel envelope list in sync via the
      on_act_current callback (which both performs the action AND removes from
      caller's list).
    """
    selected: set[int] = set()
    cursor = 0
    offset = 0
    last_msg: str = ""
    mode: str = "list"  # "list" | "read"
    read_content: list[str] = []
    read_offset = 0
    read_idx = -1
    # Rows whose first `d` press already downloaded the PDFs. Second `d` press on the same
    # row triggers `full=True` to grab remaining non-PDF attachments.
    pdf_done: set[int] = set()
    # Plan 05-03 / D-19: rows already pushed to Pennylane this session. Used to
    # render `✅✅` in `_format_envelope(pushed=True)` and to no-op repeat `p`
    # presses (D-07). Reset implicitly on F5/c-r refresh (menu re-instantiation).
    pushed_done: set[int] = set()
    # When `d` finds no PDF but a ZIP exists, we pause for a yes/no prompt instead of
    # silently deleting the ZIP. `confirm_zip_idx` is the row awaiting confirmation
    # (None when no prompt pending). Caller wrappers persist actual ZIP paths under
    # the envelope's message_id (so reindex after `e` deletions is not needed).
    confirm_zip_idx: int | None = None
    confirm_zip_names: list[str] = []
    # Plan 5.1-01 / TUI-06: bulk-DL serial-popup resume queue. When the bulk
    # `d` pool sees multiple ZIP-pending rows, the FIRST one surfaces the
    # popup immediately; the rest queue here as ``(idx, cached_zip_names)``
    # tuples (F2 — cached names avoid re-issuing IMAP FETCH at resume time).
    # After the user resolves the popup via `y` / `escape` / `q`, those
    # handlers pop the next tuple and surface the next popup.
    _bulk_dl_remaining: list[tuple[int, list[str]]] = []

    # Helpers ----------------------------------------------------------------

    def _ensure_visible() -> None:
        nonlocal offset
        if cursor < offset:
            offset = cursor
        elif cursor >= offset + viewport_rows:
            offset = cursor - viewport_rows + 1

    def _clamp_read_offset() -> None:
        nonlocal read_offset
        max_off = max(len(read_content) - viewport_rows, 0)
        if read_offset < 0:
            read_offset = 0
        elif read_offset > max_off:
            read_offset = max_off

    def _enter_read_mode() -> str | None:
        nonlocal mode, read_content, read_offset, read_idx
        if on_read_current is None or not items:
            return "✗ lecture indisponible"
        body = on_read_current(cursor)
        if body is None:
            return "✗ échec lecture"
        rendered = _render_body(body)
        read_content = rendered.splitlines() or ["(corps vide)"]
        read_offset = 0
        read_idx = cursor
        mode = "read"
        return None

    def _exit_read_mode() -> None:
        nonlocal mode, read_content, read_offset, read_idx
        mode = "list"
        read_content = []
        read_offset = 0
        read_idx = -1

    def render_title() -> FormattedText:
        if mode == "read" and 0 <= read_idx < len(items):
            return FormattedText(
                [
                    ("class:title", f" READ — {items[read_idx]} "),
                ]
            )
        return FormattedText([("class:title", title_text)])

    def render_list() -> FormattedText:
        if mode == "read":
            parts: list[tuple[str, str]] = []
            end = min(read_offset + viewport_rows, len(read_content))
            for i in range(read_offset, end):
                line = read_content[i][:200]
                parts.append(("class:item", f"{line}\n"))
            for _ in range(viewport_rows - (end - read_offset)):
                parts.append(("class:item", "\n"))
            return FormattedText(parts)

        parts = []
        end = min(offset + viewport_rows, len(items))
        for i in range(offset, end):
            is_cursor = i == cursor
            is_selected = i in selected
            marker = "[x]" if is_selected else "[ ]"
            line = f"{marker} {items[i]}"
            if is_cursor:
                parts.append(("class:cursor", f"> {line}\n"))
            else:
                parts.append(("class:item", f"  {line}\n"))
        # Pad with blank lines so the viewport always has constant height
        for _ in range(viewport_rows - (end - offset)):
            parts.append(("class:item", "\n"))
        return FormattedText(parts)

    def render_status() -> FormattedText:
        msg_suffix = f"  | {last_msg}" if last_msg else ""
        if mode == "read":
            total = len(read_content)
            line_from = read_offset + 1 if total else 0
            line_to = min(read_offset + viewport_rows, total)
            scroll_info = f"  [ligne {line_from}-{line_to}/{total}]"
            keys = (
                "↑↓/jk scroll · pgup/pgdn · g/G top/end · "
                "d=DL pdf (d·d=all) · p=Pennylane · e archive+back · enter/q back"
            )
            return FormattedText([("class:status", keys + scroll_info + msg_suffix)])

        total_now = len(items)
        scroll_info = f" [{cursor + 1}/{total_now}]" if total_now else " [0/0]"
        sel_info = f"  {len(selected)} sélectionné(s)"
        keys = (
            "↑↓/jk · space · a all · n none · enter batch · "
            "e archive · d=DL pdf (d·d=all) · p=Pennylane · r read · F5 refresh · q quit"
        )
        return FormattedText(
            [
                ("class:status", keys + scroll_info + sel_info + msg_suffix),
            ]
        )

    def render_popup() -> FormattedText:
        """Centered popup overlay for ZIP confirm prompt."""
        # Inner width = 60 (so the box renders 62 cols wide with border).
        width = 60
        names_str = ", ".join(confirm_zip_names) or "(aucun nom)"
        # Truncate long names list to fit
        if len(names_str) > width - 4:
            names_str = names_str[: width - 7] + "..."
        title = " Aucun PDF — ZIP détecté ".center(width, "─")
        empty = " " * width
        info = f"  {names_str}".ljust(width)
        action = "  Extraire le contenu ?".ljust(width)
        keys_line = "  [ y ]es  ·  [ n ]o / esc".ljust(width)
        lines = [
            f"┌{title}┐",
            f"│{empty}│",
            f"│{info}│",
            f"│{empty}│",
            f"│{action}│",
            f"│{keys_line}│",
            f"│{empty}│",
            f"└{'─' * width}┘",
        ]
        return FormattedText([("class:popup", "\n".join(lines))])

    # Keybindings ------------------------------------------------------------

    kb = KeyBindings()

    @kb.add("down")
    @kb.add("j")
    def _(event):
        nonlocal cursor, read_offset
        if mode == "read":
            read_offset += 1
            _clamp_read_offset()
            return
        if cursor < len(items) - 1:
            cursor += 1
            _ensure_visible()

    @kb.add("up")
    @kb.add("k")
    def _(event):
        nonlocal cursor, read_offset
        if mode == "read":
            read_offset -= 1
            _clamp_read_offset()
            return
        if cursor > 0:
            cursor -= 1
            _ensure_visible()

    @kb.add("pagedown")
    def _(event):
        nonlocal cursor, read_offset
        if mode == "read":
            read_offset += viewport_rows
            _clamp_read_offset()
            return
        cursor = min(cursor + viewport_rows, len(items) - 1)
        _ensure_visible()

    @kb.add("pageup")
    def _(event):
        nonlocal cursor, read_offset
        if mode == "read":
            read_offset -= viewport_rows
            _clamp_read_offset()
            return
        cursor = max(cursor - viewport_rows, 0)
        _ensure_visible()

    @kb.add("home")
    @kb.add("g")
    def _(event):
        nonlocal cursor, read_offset
        if mode == "read":
            read_offset = 0
            return
        cursor = 0
        _ensure_visible()

    @kb.add("end")
    @kb.add("G")
    def _(event):
        nonlocal cursor, read_offset
        if mode == "read":
            read_offset = max(len(read_content) - viewport_rows, 0)
            return
        cursor = max(len(items) - 1, 0)
        _ensure_visible()

    @kb.add("space")
    def _(event):
        if mode == "read":
            return
        if cursor in selected:
            selected.discard(cursor)
        else:
            selected.add(cursor)

    @kb.add("a")
    def _(event):
        if mode == "read":
            return
        selected.update(range(len(items)))

    @kb.add("n")
    def _(event):
        """Confirm refuse (when ZIP prompt active) OR clear selection (list mode)."""
        nonlocal last_msg, confirm_zip_idx
        if confirm_zip_idx is not None:
            idx = confirm_zip_idx
            if on_zip_confirm is not None:
                try:
                    on_zip_confirm(idx, False)
                except Exception:  # noqa: BLE001
                    pass
            last_msg = "✗ ZIP ignoré"
            confirm_zip_idx = None
            confirm_zip_names.clear()
            event.app.invalidate()
            return
        if mode == "read":
            return
        selected.clear()

    @kb.add("r")
    def _(event):
        """List mode: enter read mode on cursor. Read mode: no-op."""
        nonlocal last_msg
        if confirm_zip_idx is not None:
            return
        if mode == "read":
            return
        err = _enter_read_mode()
        if err:
            last_msg = err
        else:
            last_msg = ""
        event.app.invalidate()

    @kb.add("f5")
    @kb.add("c-r")
    def _(event):
        if confirm_zip_idx is not None:
            return
        if mode == "read":
            return
        event.app.exit(result=TriageResult(action="refresh"))

    @kb.add("d")
    def _(event):
        """Download attachments of current row WITHOUT archiving. Works in both modes.

        First `d` press on a row: PDF-only download.
            - If mail has no PDF but at least one ZIP, enters a `y/n` confirm overlay
              asking whether to extract the ZIP. ZIPs are NOT deleted until decision.
        Second `d` press on the same row: download remaining (non-PDF) attachments.

        Plan 5.1-01: in list mode with non-empty selection, bulk-DL every selected
        row (TUI-05); ZIP-pending rows surface the existing popup one at a time
        and queue subsequent ZIPs via _bulk_dl_remaining (TUI-06).
        """
        nonlocal last_msg, confirm_zip_idx
        if on_download_current is None:
            last_msg = "✗ download indisponible"
            event.app.invalidate()
            return
        if confirm_zip_idx is not None:
            return  # blocked: resolve confirm prompt first

        # Plan 5.1-01 / TUI-05: bulk path on list-mode selection.
        if mode == "list" and selected:
            last_msg = "… exécution en cours"
            event.app.invalidate()
            msg, newly_dl, pending_zip_row, pending_zip_names, remaining_zip = (
                _handle_d_keypress(
                    on_download_current=on_download_current,
                    selected=selected,
                    pdf_done=pdf_done,
                )
            )
            if msg is not None:
                # The on_download_current callback already mutates items[idx]
                # via the closure in triage_mailbox._download_current; we only
                # need to track pdf_done here.
                for didx in newly_dl:
                    pdf_done.add(didx)
                last_msg = msg
                # TUI-06: surface the first pending ZIP popup; queue the rest.
                # F2 — _bulk_dl_remaining is list[tuple[int, list[str]]] so the
                # y/escape/q resume handlers reuse cached names directly without
                # re-invoking on_download_current at resume time.
                if pending_zip_row is not None:
                    confirm_zip_idx = pending_zip_row
                    confirm_zip_names[:] = pending_zip_names
                    _bulk_dl_remaining[:] = remaining_zip
                event.app.invalidate()
                return
            # Defensive fall-through (shouldn't reach).

        if mode == "read":
            idx = read_idx
        else:
            if not items:
                last_msg = "✗ liste vide"
                event.app.invalidate()
                return
            idx = cursor
        full = idx in pdf_done
        try:
            ok, info, pending = on_download_current(idx, full)
        except Exception as exc:  # noqa: BLE001 — surface as status, don't crash TUI
            last_msg = f"✗ erreur DL: {exc}"
            event.app.invalidate()
            return
        if pending:
            confirm_zip_idx = idx
            confirm_zip_names[:] = pending
            last_msg = ""
            event.app.invalidate()
            return
        if ok:
            if full:
                last_msg = f"✓ DL all: {info}"
            else:
                pdf_done.add(idx)
                last_msg = f"✓ DL pdf: {info}  (d à nouveau = autres PJ)"
        else:
            last_msg = f"✗ DL: {info}"
        event.app.invalidate()

    @kb.add("p")
    def _(event):  # noqa: D401
        """Push current row's PDF to Pennylane. Works in list AND read modes (D-01).

        - Single 'p' on a no-sink mailbox → status bar "✗ Pennylane non configuré…" (D-11).
        - Single 'p' on already-pushed row → "✓ déjà envoyé Pennylane" (D-07, no API call).
        - Single 'p' on row without prior `d` → auto-runs `d` first (D-02).
        - Multi-row selection + 'p' → bulk push pool (D-03, T-05-03-03 capped at 25).
        """
        nonlocal last_msg, pushed_done
        if confirm_zip_idx is not None:
            return  # ZIP overlay takes precedence
        if mode == "read":
            idx = read_idx
        else:
            if not items and not selected:
                last_msg = "✗ liste vide"
                event.app.invalidate()
                return
            idx = cursor

        msg, new_pushed_done = _handle_p_keypress(
            on_push_current=on_push_current,
            on_download_current=on_download_current,
            idx=idx,
            selected=selected,
            pdf_done=pdf_done,
            pushed_done=pushed_done,
            bulk_pool_workers=bulk_push_workers,
        )
        # Detect newly-pushed indices and refresh their items[] rendering.
        newly_pushed = new_pushed_done - pushed_done
        pushed_done.clear()
        pushed_done.update(new_pushed_done)
        # Caller's _format_envelope is rebuilt by triage_mailbox / grab_mailbox via
        # the envelopes list — but the menu only sees `items: list[str]`. We can't
        # rebuild without the envelopes; the caller MUST re-render via callbacks.
        # For now: we don't mutate items[] here — the next refresh will show ✅✅.
        # However, for the UI to update IMMEDIATELY we ask the on_push_current
        # callback machinery to update items[] when it can (the triage_mailbox
        # closure does this). The status message communicates success regardless.
        last_msg = msg
        # Mark also pdf_done since push implies download succeeded
        for i in newly_pushed:
            pdf_done.add(i)
        event.app.invalidate()

    @kb.add("y")
    def _(event):
        """Confirm extract: accept ZIP extraction for the pending row."""
        nonlocal last_msg, confirm_zip_idx
        if confirm_zip_idx is None or on_zip_confirm is None:
            return
        idx = confirm_zip_idx
        try:
            ok, info = on_zip_confirm(idx, True)
        except Exception as exc:  # noqa: BLE001
            last_msg = f"✗ extract: {exc}"
            confirm_zip_idx = None
            confirm_zip_names.clear()
            # Plan 5.1-01 / TUI-06: even on extract error, surface the next
            # queued ZIP so the user doesn't get stuck.
            if _bulk_dl_remaining:
                next_idx, next_names = _bulk_dl_remaining.pop(0)
                confirm_zip_idx = next_idx
                confirm_zip_names[:] = next_names
            event.app.invalidate()
            return
        if ok:
            pdf_done.add(idx)
            last_msg = f"✓ ZIP extrait: {info}"
            if mode == "read":
                _exit_read_mode()
        else:
            last_msg = f"✗ extract: {info}"
        confirm_zip_idx = None
        confirm_zip_names.clear()
        # Plan 5.1-01 / TUI-06: bulk-DL resume. If more ZIPs are queued, surface
        # the next one immediately. Each entry is (idx, cached_names) — pop the
        # tuple and reuse the cached names directly (F2 — NO re-fetch via
        # on_download_current at resume time).
        if _bulk_dl_remaining:
            next_idx, next_names = _bulk_dl_remaining.pop(0)
            confirm_zip_idx = next_idx
            confirm_zip_names[:] = next_names
        event.app.invalidate()

    @kb.add("e")
    def _(event):
        """List mode: act on cursor + remove row. Read mode: same act, then back to list."""
        nonlocal cursor, offset, last_msg
        if confirm_zip_idx is not None:
            return
        if mode == "read":
            if on_act_current is None:
                last_msg = "✗ aucune action configurée"
                event.app.invalidate()
                return
            idx = read_idx
            try:
                ok = on_act_current(idx)
            except Exception as exc:  # noqa: BLE001
                last_msg = f"✗ erreur: {exc}"
                event.app.invalidate()
                return
            if not ok:
                last_msg = f"✗ échec ligne {idx + 1}"
                event.app.invalidate()
                return
            del items[idx]
            selected.discard(idx)
            new_selected = {s if s < idx else s - 1 for s in selected}
            selected.clear()
            selected.update(new_selected)
            pdf_done.discard(idx)
            new_pdf = {s if s < idx else s - 1 for s in pdf_done}
            pdf_done.clear()
            pdf_done.update(new_pdf)
            # Plan 05-03 / T-05-03-04: reindex pushed_done identically at the
            # read-mode `e` site so subsequent `✅✅` renders land on the right rows.
            new_pushed = _reindex_pushed_done(pushed_done, deleted_idx=idx)
            pushed_done.clear()
            pushed_done.update(new_pushed)
            if cursor >= len(items):
                cursor = max(len(items) - 1, 0)
            if offset > 0 and offset + viewport_rows > len(items):
                offset = max(len(items) - viewport_rows, 0)
            _exit_read_mode()
            if not items:
                last_msg = "✓ liste vide — quit"
                event.app.exit(result=TriageResult(action="quit"))
            else:
                last_msg = f"✓ ligne traitée (reste {len(items)})"
                event.app.invalidate()
            return

        # Plan 5.1-01 / TUI-04: bulk archive on selection. When selection is
        # non-empty, delegate to the pure helper (ThreadPoolExecutor + per-row
        # exception isolation), then apply deletions in reverse order so lower
        # indices stay stable (T-05.1-01-01).
        if selected and on_act_current is not None:
            last_msg = "… exécution en cours"
            event.app.invalidate()
            msg, deleted_desc, new_pdf, new_pushed = _handle_e_keypress(
                on_act_current=on_act_current,
                selected=selected,
                pdf_done=pdf_done,
                pushed_done=pushed_done,
            )
            if msg is not None:
                # T-05.1-01-01: reverse-order delete keeps lower indices stable.
                for d in deleted_desc:
                    del items[d]
                selected.clear()
                pdf_done.clear()
                pdf_done.update(new_pdf)
                pushed_done.clear()
                pushed_done.update(new_pushed)
                # Cursor / offset adjust (same math as single-row block).
                if cursor >= len(items):
                    cursor = max(len(items) - 1, 0)
                if offset > 0 and offset + viewport_rows > len(items):
                    offset = max(len(items) - viewport_rows, 0)
                if not items:
                    last_msg = msg + " — liste vide"
                    event.app.exit(result=TriageResult(action="quit"))
                else:
                    last_msg = msg
                    event.app.invalidate()
                return
            # Defensive fall-through (shouldn't reach: selected non-empty +
            # on_act_current non-None means the helper ran the bulk path).

        last_msg = "… exécution en cours"
        event.app.invalidate()
        if on_act_current is None:
            last_msg = "✗ aucune action configurée"
            event.app.invalidate()
            return
        if not items:
            last_msg = "✗ liste vide"
            event.app.invalidate()
            return
        idx = cursor
        try:
            ok = on_act_current(idx)
        except Exception as exc:  # noqa: BLE001 — surface as status, don't crash TUI
            last_msg = f"✗ erreur: {exc}"
            event.app.invalidate()
            return
        if not ok:
            last_msg = f"✗ échec ligne {idx + 1}"
            event.app.invalidate()
            return
        # Remove from items + reindex selected set
        del items[idx]
        selected.discard(idx)
        # Shift selected indices > removed down by 1
        new_selected = {s if s < idx else s - 1 for s in selected}
        selected.clear()
        selected.update(new_selected)
        pdf_done.discard(idx)
        new_pdf = {s if s < idx else s - 1 for s in pdf_done}
        pdf_done.clear()
        pdf_done.update(new_pdf)
        # Plan 05-03 / T-05-03-04: reindex pushed_done at the list-mode `e` site too.
        new_pushed = _reindex_pushed_done(pushed_done, deleted_idx=idx)
        pushed_done.clear()
        pushed_done.update(new_pushed)
        # Adjust cursor and offset
        if cursor >= len(items):
            cursor = max(len(items) - 1, 0)
        if offset > 0 and offset + viewport_rows > len(items):
            offset = max(len(items) - viewport_rows, 0)
        if not items:
            last_msg = "✓ liste vide — quit"
            event.app.exit(result=TriageResult(action="quit"))
        else:
            last_msg = f"✓ ligne traitée (reste {len(items)})"
            event.app.invalidate()

    @kb.add("enter")
    def _(event):
        nonlocal last_msg
        if confirm_zip_idx is not None:
            return
        if mode == "read":
            _exit_read_mode()
            last_msg = ""
            event.app.invalidate()
            return
        event.app.exit(result=TriageResult(action="archive", selected=sorted(selected)))

    @kb.add("q")
    @kb.add("escape")
    @kb.add("c-c")
    def _(event):
        """Cancel ZIP confirm if pending, else exit current mode/app."""
        nonlocal last_msg, confirm_zip_idx
        if confirm_zip_idx is not None:
            idx = confirm_zip_idx
            if on_zip_confirm is not None:
                try:
                    on_zip_confirm(idx, False)
                except Exception:  # noqa: BLE001
                    pass
            last_msg = "✗ ZIP ignoré"
            confirm_zip_idx = None
            confirm_zip_names.clear()
            # Plan 5.1-01 / TUI-06: bulk-DL resume after decline — surface the
            # next queued ZIP so the user can decline several in a row.
            if _bulk_dl_remaining:
                next_idx, next_names = _bulk_dl_remaining.pop(0)
                confirm_zip_idx = next_idx
                confirm_zip_names[:] = next_names
            event.app.invalidate()
            return
        if mode == "read":
            _exit_read_mode()
            last_msg = ""
            event.app.invalidate()
            return
        event.app.exit(result=TriageResult(action="quit"))

    # Layout -----------------------------------------------------------------

    main = HSplit(
        [
            Window(FormattedTextControl(render_title), height=1, style="class:title"),
            Window(FormattedTextControl(render_list), height=viewport_rows),
            Window(FormattedTextControl(render_status), height=1, style="class:status"),
        ]
    )
    # Centered floating popup shown when a ZIP confirm prompt is pending. Width 62 cols
    # (60 inner + 2 border), height 8 lines. Float() with no x/y centers automatically.
    popup_window = Window(
        FormattedTextControl(render_popup),
        style="class:popup",
        width=62,
        height=8,
    )
    popup_float = Float(
        content=ConditionalContainer(
            popup_window,
            filter=Condition(lambda: confirm_zip_idx is not None),
        ),
    )
    layout = Layout(FloatContainer(content=main, floats=[popup_float]))

    style = Style.from_dict(
        {
            "title": "bg:#005f87 #ffffff bold",
            "status": "bg:#444444 #ffff87",
            "cursor": "bg:#005faf #ffff00 bold",
            "item": "",
            "popup": "bg:#aa0000 #ffffff bold",
        }
    )

    app: Application = Application(
        layout=layout,
        key_bindings=kb,
        # full_screen=True so subprocess (Himalaya) warnings to /dev/tty don't
        # garble the TUI mid-action.
        full_screen=True,
        style=style,
        mouse_support=False,
    )
    result = app.run()
    return result if isinstance(result, TriageResult) else TriageResult(action="quit")


def triage_mailbox(
    settings: SparkCliSettings,
    mailbox: MailboxConfig,
    viewport_rows: int | None = None,
    *,
    db_path: Path | None = None,
) -> None:
    """Run the interactive triage TUI for one mailbox.

    Loops: fetch → show menu → action → repeat (refresh) OR exit.

    Args:
        settings: full sparkcli config (used for adapter init).
        mailbox: which mailbox to triage.
        viewport_rows: override config's triage.viewport_rows.
        db_path: state.db path for Pennylane idempotence (D-06) + push persistence.
            When None, Pennylane push is still functional but idempotence and
            partial-failure persistence are skipped.
    """
    adapter = HimalayaAdapter(settings)
    folder = mailbox.gmail_archive_folder
    rows = viewport_rows or settings.triage.viewport_rows

    # Plan 05-03 / Pitfall 4: build sink ONCE at entry, close in `finally`.
    # `make_sink` dispatches to NoopSinkAdapter when the mailbox has no
    # `pennylane_token_source`; the `p` keybind handles that case via D-11.
    sink = make_sink(mailbox, settings.pennylane)
    try:
        _triage_mailbox_loop(
            settings=settings,
            mailbox=mailbox,
            adapter=adapter,
            sink=sink,
            db_path=db_path,
            folder=folder,
            rows=rows,
        )
    finally:
        try:
            sink.close()
        except Exception:  # noqa: BLE001 — close() must NEVER mask the original exception
            pass


def _triage_mailbox_loop(
    *,
    settings: SparkCliSettings,
    mailbox: MailboxConfig,
    adapter: HimalayaAdapter,
    sink,  # InvoiceSinkAdapter
    db_path: Path | None,
    folder: str,
    rows: int,
) -> None:
    """Inner triage loop — extracted so `triage_mailbox` can wrap it in try/finally."""
    while True:
        typer.echo(f"\n◆ Fetch [{mailbox.name}] — INBOX …")
        envelopes = _fetch_envelopes(adapter, mailbox)
        if not envelopes:
            typer.secho(
                f"sparkcli: INBOX [{mailbox.name}] is empty or unreachable.",
                fg=typer.colors.YELLOW,
            )
            break

        _populate_attachment_counts(adapter, envelopes)
        items = [_format_envelope(e) for e in envelopes]
        title = f" Triage [{mailbox.name}] — {len(envelopes)} email(s) INBOX "

        def _archive_current(idx: int) -> bool:
            """Callback for `e` keybind: archive single envelope, remove from list on success."""
            env = envelopes[idx]
            try:
                adapter.move_to_archive(env, folder)
            except MailAdapterError:
                return False
            del envelopes[idx]
            return True

        def _read_current(idx: int) -> str | None:
            return adapter.read_message_body(envelopes[idx])

        triage_dl_root = (
            Path(str(settings.output.root)).expanduser()
            if settings.output.root
            else None
        )
        # ZIPs left on disk pending user y/n decision. Keyed by message_id (stable across
        # row deletions) so reindex after `e` is not required.
        pending_zips: dict[str, tuple[list[Path], Path]] = {}

        def _download_current(
            idx: int, full: bool
        ) -> tuple[bool, str, list[str] | None]:
            if triage_dl_root is None:
                return False, "output.root non configuré", None
            dest = triage_dl_root / mailbox.name
            try:
                dest.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return False, f"mkdir {dest}: {exc}", None
            env = envelopes[idx]
            try:
                if full:
                    downloaded = _download_remaining(adapter, env, dest)
                    items[idx] = _format_envelope(env, downloaded=True)
                    if not downloaded:
                        return True, "aucun autre fichier", None
                    return True, ", ".join(p.name for p in downloaded), None
                pdfs, zips = _download_pdf_or_pending_zip(adapter, env, dest)
            except MailAdapterError as exc:
                return False, str(exc), None
            if pdfs:
                items[idx] = _format_envelope(env, downloaded=True)
                return True, ", ".join(p.name for p in pdfs), None
            if zips:
                pending_zips[env.message_id] = (zips, dest)
                return True, "", [z.name for z in zips]
            return True, "aucun PDF", None

        def _zip_confirm(idx: int, accept: bool) -> tuple[bool, str]:
            env = envelopes[idx]
            entry = pending_zips.pop(env.message_id, None)
            if entry is None:
                return False, "aucun ZIP pending"
            zips, dest = entry
            if not accept:
                for z in zips:
                    try:
                        z.unlink()
                    except OSError:
                        pass
                return True, "ZIP supprimé"
            extracted = _extract_and_delete_zips(env, zips, dest)
            if not extracted:
                return False, "extract échoué"
            items[idx] = _format_envelope(env, downloaded=True)
            return True, ", ".join(p.name for p in extracted)

        # Plan 05-03 — build the Pennylane push closure ONCE per fetch (envelopes
        # / items / output_root are stable across the menu lifecycle). The closure
        # captures `sink` (built once per triage_mailbox invocation) so multiple
        # `p` presses share a single httpx.Client connection pool (Pitfall 4).
        _push_current_cb: Callable[[int, bool], tuple[bool, str]] | None
        if isinstance(sink, NoopSinkAdapter):
            _push_current_cb = None  # D-11 path — TUI surfaces no-sink message
        elif triage_dl_root is None:
            _push_current_cb = None  # no output dir → PDF push path unresolvable
        else:
            _base_push = _make_push_current(
                sink=sink,
                db_path=db_path,
                envelopes_by_idx=envelopes,
                output_root=triage_dl_root,
                mailbox_name=mailbox.name,
            )

            def _push_current_wrap(idx: int, is_bulk: bool) -> tuple[bool, str]:
                """Update items[idx] rendering on push success (✅✅)."""
                ok, msg = _base_push(idx, is_bulk)
                if ok and 0 <= idx < len(items):
                    try:
                        items[idx] = _format_envelope(
                            envelopes[idx], downloaded=True, pushed=True
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return ok, msg

            _push_current_cb = _push_current_wrap

        result = _run_triage_menu(
            items,
            title,
            rows,
            on_act_current=_archive_current,
            on_read_current=_read_current,
            on_download_current=_download_current,
            on_zip_confirm=_zip_confirm,
            on_push_current=_push_current_cb,
            bulk_push_workers=settings.pennylane.bulk_push_workers,
        )

        if result.action == "refresh":
            continue

        if result.action == "quit":
            typer.echo("sparkcli: triage aborted, no archive done.")
            break

        # archive
        if not result.selected:
            typer.echo("sparkcli: nothing selected, nothing archived.")
            break

        selected_envelopes = [envelopes[i] for i in result.selected]
        typer.echo(
            f"\n◆ Archive [{mailbox.name}] — {len(selected_envelopes)} email(s) → {folder}"
            f"  (pool={PARALLEL_WORKERS})"
        )

        def _archive_one(env: EmailEnvelope) -> tuple[EmailEnvelope, str | None]:
            """Run move_to_archive; return (env, error_str_or_None)."""
            try:
                adapter.move_to_archive(env, folder)
                return env, None
            except MailAdapterError as exc:
                return env, str(exc)

        success = 0
        failed = 0
        with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
            futures = [pool.submit(_archive_one, env) for env in selected_envelopes]
            for fut in as_completed(futures):
                env, err = fut.result()
                label = _format_envelope(env)[:90]
                if err is None:
                    typer.secho(f"  ✓ {label}", fg=typer.colors.GREEN)
                    success += 1
                else:
                    typer.secho(f"  ✗ {label}  → {err}", fg=typer.colors.RED)
                    failed += 1

        typer.echo(f"\nsparkcli: {success} archived, {failed} failed.")
        if not typer.confirm("Re-fetch and continue?", default=False):
            break


def _resolve_download_dest(settings: SparkCliSettings) -> Path:
    """Return the download destination directory.

    Priority:
    1. settings.output.root if set and the path exists OR can be created.
    2. Otherwise: prompt user with PathCompleter autocomplete.
    """
    configured = settings.output.root
    if configured:
        configured = Path(str(configured)).expanduser()
        try:
            configured.mkdir(parents=True, exist_ok=True)
            return configured
        except OSError as exc:
            typer.secho(
                f"sparkcli: configured output path '{configured}' is invalid ({exc}). "
                "Pick one:",
                fg=typer.colors.YELLOW,
            )

    completer = PathCompleter(only_directories=True, expanduser=True)
    while True:
        raw = pt_prompt(
            "Download dest path: ",
            completer=completer,
            complete_while_typing=True,
        ).strip()
        if not raw:
            typer.secho("  → entrée vide", fg=typer.colors.YELLOW)
            continue
        dest = Path(raw).expanduser()
        try:
            dest.mkdir(parents=True, exist_ok=True)
            return dest
        except OSError as exc:
            typer.secho(f"  → cannot create {dest} ({exc})", fg=typer.colors.YELLOW)


def grab_mailbox(
    settings: SparkCliSettings,
    mailbox: MailboxConfig,
    *,
    db_path: Path | None = None,
) -> None:
    """Interactive TUI: pick emails, download their attachments, archive after success.

    Files are written under `<dest>/<mailbox_name>/` with their original filenames.
    Subdir per mailbox prevents collisions across accounts.

    Args:
        db_path: state.db path for Pennylane idempotence (D-06) — same wiring as
            ``triage_mailbox``.
    """
    adapter = HimalayaAdapter(settings)
    folder = mailbox.gmail_archive_folder
    rows = settings.triage.viewport_rows

    base_dest = _resolve_download_dest(settings)
    mailbox_dest = base_dest / mailbox.name
    mailbox_dest.mkdir(parents=True, exist_ok=True)

    # Plan 05-03 / Pitfall 4: same sink-lifecycle pattern as triage_mailbox.
    sink = make_sink(mailbox, settings.pennylane)
    try:
        _grab_mailbox_loop(
            settings=settings,
            mailbox=mailbox,
            adapter=adapter,
            sink=sink,
            db_path=db_path,
            folder=folder,
            rows=rows,
            base_dest=base_dest,
            mailbox_dest=mailbox_dest,
        )
    finally:
        try:
            sink.close()
        except Exception:  # noqa: BLE001
            pass


def _grab_mailbox_loop(
    *,
    settings: SparkCliSettings,
    mailbox: MailboxConfig,
    adapter: HimalayaAdapter,
    sink,  # InvoiceSinkAdapter
    db_path: Path | None,
    folder: str,
    rows: int,
    base_dest: Path,
    mailbox_dest: Path,
) -> None:
    """Inner grab loop — extracted so `grab_mailbox` can wrap it in try/finally."""
    while True:
        typer.echo(f"\n◆ Fetch [{mailbox.name}] — INBOX …")
        envelopes = _fetch_envelopes(adapter, mailbox)
        if not envelopes:
            typer.secho(
                f"sparkcli: INBOX [{mailbox.name}] is empty or unreachable.",
                fg=typer.colors.YELLOW,
            )
            break

        _populate_attachment_counts(adapter, envelopes)
        items = [_format_envelope(e) for e in envelopes]
        title = f" Grab [{mailbox.name}] — {len(envelopes)} email(s) INBOX → {mailbox_dest} "

        def _grab_current(idx: int) -> bool:
            """Callback for `e` keybind: download PJ + archive single envelope.

            Removes envelope from list on full success (download + archive both pass).
            """
            env = envelopes[idx]
            try:
                _download_and_rename(adapter, env, mailbox_dest)
            except MailAdapterError:
                return False
            try:
                adapter.move_to_archive(env, folder)
            except MailAdapterError:
                # Download succeeded but archive failed — keep in list for retry
                return False
            del envelopes[idx]
            return True

        def _read_current(idx: int) -> str | None:
            return adapter.read_message_body(envelopes[idx])

        pending_zips: dict[str, tuple[list[Path], Path]] = {}

        def _download_current(
            idx: int, full: bool
        ) -> tuple[bool, str, list[str] | None]:
            env = envelopes[idx]
            try:
                if full:
                    downloaded = _download_remaining(adapter, env, mailbox_dest)
                    items[idx] = _format_envelope(env, downloaded=True)
                    if not downloaded:
                        return True, "aucun autre fichier", None
                    return True, ", ".join(p.name for p in downloaded), None
                pdfs, zips = _download_pdf_or_pending_zip(adapter, env, mailbox_dest)
            except MailAdapterError as exc:
                return False, str(exc), None
            if pdfs:
                items[idx] = _format_envelope(env, downloaded=True)
                return True, ", ".join(p.name for p in pdfs), None
            if zips:
                pending_zips[env.message_id] = (zips, mailbox_dest)
                return True, "", [z.name for z in zips]
            return True, "aucun PDF", None

        def _zip_confirm(idx: int, accept: bool) -> tuple[bool, str]:
            env = envelopes[idx]
            entry = pending_zips.pop(env.message_id, None)
            if entry is None:
                return False, "aucun ZIP pending"
            zips, dest = entry
            if not accept:
                for z in zips:
                    try:
                        z.unlink()
                    except OSError:
                        pass
                return True, "ZIP supprimé"
            extracted = _extract_and_delete_zips(env, zips, dest)
            if not extracted:
                return False, "extract échoué"
            items[idx] = _format_envelope(env, downloaded=True)
            return True, ", ".join(p.name for p in extracted)

        # Plan 05-03 — wire Pennylane push (same shape as triage_mailbox).
        _push_current_cb: Callable[[int, bool], tuple[bool, str]] | None
        if isinstance(sink, NoopSinkAdapter):
            _push_current_cb = None  # D-11
        else:
            _base_push = _make_push_current(
                sink=sink,
                db_path=db_path,
                envelopes_by_idx=envelopes,
                output_root=base_dest,
                mailbox_name=mailbox.name,
            )

            def _push_current_wrap(idx: int, is_bulk: bool) -> tuple[bool, str]:
                ok, msg = _base_push(idx, is_bulk)
                if ok and 0 <= idx < len(items):
                    try:
                        items[idx] = _format_envelope(
                            envelopes[idx], downloaded=True, pushed=True
                        )
                    except Exception:  # noqa: BLE001
                        pass
                return ok, msg

            _push_current_cb = _push_current_wrap

        result = _run_triage_menu(
            items,
            title,
            rows,
            on_act_current=_grab_current,
            on_read_current=_read_current,
            on_download_current=_download_current,
            on_zip_confirm=_zip_confirm,
            on_push_current=_push_current_cb,
            bulk_push_workers=settings.pennylane.bulk_push_workers,
        )

        if result.action == "refresh":
            continue
        if result.action == "quit":
            typer.echo("sparkcli: grab aborted.")
            break
        if not result.selected:
            typer.echo("sparkcli: nothing selected.")
            break

        selected_envelopes = [envelopes[i] for i in result.selected]
        typer.echo(
            f"\n◆ Download+Archive [{mailbox.name}] — "
            f"{len(selected_envelopes)} email(s) → {mailbox_dest}  (pool={PARALLEL_WORKERS})"
        )

        def _grab_one(
            env: EmailEnvelope,
        ) -> tuple[EmailEnvelope, str | None, str | None, list[Path]]:
            """Download then archive. Returns (env, dl_err, arc_err, downloaded_paths)."""
            try:
                downloaded = _download_and_rename(adapter, env, mailbox_dest)
            except MailAdapterError as exc:
                return env, str(exc), None, []
            try:
                adapter.move_to_archive(env, folder)
                return env, None, None, downloaded
            except MailAdapterError as exc:
                return env, None, str(exc), downloaded

        success_dl = 0
        success_archive = 0
        failed_dl = 0
        failed_archive = 0

        with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
            futures = [pool.submit(_grab_one, env) for env in selected_envelopes]
            for fut in as_completed(futures):
                env, dl_err, arc_err, downloaded = fut.result()
                label = _format_envelope(env)[:90]
                if dl_err:
                    typer.secho(f"  ✗ DL  {label}  → {dl_err}", fg=typer.colors.RED)
                    failed_dl += 1
                    continue
                if downloaded:
                    names = ", ".join(p.name for p in downloaded)
                    typer.secho(f"  ✓ DL  {label}  → {names}", fg=typer.colors.GREEN)
                else:
                    typer.echo(f"  · DL  {label}  → no attachment")
                success_dl += 1
                if arc_err:
                    typer.secho(f"  ✗ ARC {label}  → {arc_err}", fg=typer.colors.RED)
                    failed_archive += 1
                else:
                    typer.secho(f"  ✓ ARC {label}  → {folder}", fg=typer.colors.GREEN)
                    success_archive += 1

        typer.echo(
            f"\nsparkcli: downloaded {success_dl} email(s) "
            f"({failed_dl} failed), archived {success_archive} email(s) "
            f"({failed_archive} failed)."
        )
        if not typer.confirm("Re-fetch and continue?", default=False):
            break

"""Interactive TUI to triage Gmail INBOX emails and archive selected ones via Himalaya.

Built on prompt_toolkit for full control:
- Fixed configurable viewport (`triage.viewport_rows` in config.toml or `--rows` flag)
- Smooth scrolling within viewport when items > viewport
- Custom keybinds for r=refresh and q=quit

Lighter than `sparkcli run` — no LLM classification, no PDF download.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

# Max concurrent Himalaya subprocesses. Gmail allows ~15 IMAP connections per account.
# Both pools set to 10 — near the safe ceiling. Mutating ops (archive/move) and read ops
# (message read for attachment count) both benefit from the higher concurrency.
PARALLEL_WORKERS = 10
READ_WORKERS = 10

import typer
from prompt_toolkit import Application
from prompt_toolkit import prompt as pt_prompt
from prompt_toolkit.completion import PathCompleter
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import Style

from sparkcli.config import MailboxConfig, SparkCliSettings
from sparkcli.mail import EmailEnvelope, MailAdapterError
from sparkcli.mail.himalaya import HimalayaAdapter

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
    date_str = env.received_at.strftime("%Y-%m-%d") if env.received_at else "unknown-date"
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


def _download_pdf_only(
    adapter: HimalayaAdapter, env: EmailEnvelope, dest: Path
) -> list[Path]:
    """Download all PJ from the envelope, KEEP only `.pdf`, delete the rest. Rename PDFs.

    Himalaya has no per-PJ filter — we DL everything then prune. The non-PDF files are
    only removed if they were *newly* written by this call (don't touch pre-existing).
    """
    before = {p for p in dest.iterdir() if p.is_file()} if dest.exists() else set()
    all_files = adapter.download_attachments(env, dest)
    new_files = [p for p in all_files if p not in before]
    pdfs = [p for p in new_files if p.suffix.lower() == ".pdf"]
    for p in new_files:
        if p.suffix.lower() != ".pdf":
            try:
                p.unlink()
            except OSError:
                pass
    return _rename_downloaded(env, pdfs)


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


def _format_envelope(env: EmailEnvelope, *, downloaded: bool = False) -> str:
    """One-line label for an envelope: subject | PJ count | sender | date.

    PJ field width is fixed at 4 *visual* cells. `📎` renders as 2 cells in most
    terminals but counts as 1 in `len()`, so Python f-string padding (`{pj:<5}`)
    would misalign rows that have/lack the emoji. Build the field by hand:
    - downloaded:  "✅  "       (2 + 2 = 4 cells) — overrides PJ count display
    - no PJ:       "    "       (4 spaces)
    - unknown:     " ?  "       (4 cells)
    - 1 digit:     "📎N "       (2 + 1 + 1 = 4 cells)
    - 2 digits:    "📎NN"       (2 + 2 = 4 cells)
    """
    date_str = env.received_at.strftime("%m-%d %H:%M") if env.received_at else "?"
    sender = (env.sender_email or "?").split("@")[0]
    subj = (env.subject or "(no subject)").replace("\n", " ").replace("\r", " ")
    if downloaded:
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
        typer.secho(f"sparkcli: fetch failed for '{mailbox.name}': {exc}", fg=typer.colors.RED, err=True)
        return []


def _run_triage_menu(
    items: list[str],
    title_text: str,
    viewport_rows: int,
    on_act_current: Callable[[int], bool] | None = None,
    on_read_current: Callable[[int], str | None] | None = None,
    on_download_current: Callable[[int, bool], tuple[bool, str]] | None = None,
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
        read_content = body.splitlines() or ["(corps vide)"]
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
            return FormattedText([
                ("class:title", f" READ — {items[read_idx]} "),
            ])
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
                "d=DL pdf (d·d=all) · e archive+back · enter/q back"
            )
            return FormattedText([("class:status", keys + scroll_info + msg_suffix)])

        total_now = len(items)
        scroll_info = (
            f" [{cursor + 1}/{total_now}]" if total_now else " [0/0]"
        )
        sel_info = f"  {len(selected)} sélectionné(s)"
        keys = (
            "↑↓/jk · space · a all · n none · enter batch · "
            "e archive · d=DL pdf (d·d=all) · r read · F5 refresh · q quit"
        )
        return FormattedText([
            ("class:status", keys + scroll_info + sel_info + msg_suffix),
        ])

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
        if mode == "read":
            return
        selected.clear()

    @kb.add("r")
    def _(event):
        """List mode: enter read mode on cursor. Read mode: no-op."""
        nonlocal last_msg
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
        if mode == "read":
            return
        event.app.exit(result=TriageResult(action="refresh"))

    @kb.add("d")
    def _(event):
        """Download attachments of current row WITHOUT archiving. Works in both modes.

        First `d` press on a row: PDF-only download.
        Second `d` press on the same row: download remaining (non-PDF) attachments.
        Third+ press: no-op with status message.
        """
        nonlocal last_msg
        if on_download_current is None:
            last_msg = "✗ download indisponible"
            event.app.invalidate()
            return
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
            ok, info = on_download_current(idx, full)
        except Exception as exc:  # noqa: BLE001 — surface as status, don't crash TUI
            last_msg = f"✗ erreur DL: {exc}"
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

    @kb.add("e")
    def _(event):
        """List mode: act on cursor + remove row. Read mode: same act, then back to list."""
        nonlocal cursor, offset, last_msg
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
        nonlocal last_msg
        if mode == "read":
            _exit_read_mode()
            last_msg = ""
            event.app.invalidate()
            return
        event.app.exit(result=TriageResult(action="quit"))

    # Layout -----------------------------------------------------------------

    layout = Layout(HSplit([
        Window(FormattedTextControl(render_title), height=1, style="class:title"),
        Window(FormattedTextControl(render_list), height=viewport_rows),
        Window(FormattedTextControl(render_status), height=1, style="class:status"),
    ]))

    style = Style.from_dict({
        "title": "bg:#005f87 #ffffff bold",
        "status": "bg:#444444 #ffff87",
        "cursor": "bg:#005faf #ffff00 bold",
        "item": "",
    })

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
) -> None:
    """Run the interactive triage TUI for one mailbox.

    Loops: fetch → show menu → action → repeat (refresh) OR exit.

    Args:
        settings: full sparkcli config (used for adapter init).
        mailbox: which mailbox to triage.
        viewport_rows: override config's triage.viewport_rows.
    """
    adapter = HimalayaAdapter(settings)
    folder = mailbox.gmail_archive_folder
    rows = viewport_rows or settings.triage.viewport_rows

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

        triage_dl_root = Path(str(settings.output.root)).expanduser() if settings.output.root else None

        def _download_current(idx: int, full: bool) -> tuple[bool, str]:
            if triage_dl_root is None:
                return False, "output.root non configuré"
            dest = triage_dl_root / mailbox.name
            try:
                dest.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return False, f"mkdir {dest}: {exc}"
            env = envelopes[idx]
            try:
                if full:
                    downloaded = _download_remaining(adapter, env, dest)
                else:
                    downloaded = _download_pdf_only(adapter, env, dest)
            except MailAdapterError as exc:
                return False, str(exc)
            # Swap row label to show green check (downloaded marker survives until refresh)
            items[idx] = _format_envelope(env, downloaded=True)
            if not downloaded:
                return True, "aucun autre fichier" if full else "aucun PDF"
            return True, ", ".join(p.name for p in downloaded)

        result = _run_triage_menu(
            items,
            title,
            rows,
            on_act_current=_archive_current,
            on_read_current=_read_current,
            on_download_current=_download_current,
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


def grab_mailbox(settings: SparkCliSettings, mailbox: MailboxConfig) -> None:
    """Interactive TUI: pick emails, download their attachments, archive after success.

    Files are written under `<dest>/<mailbox_name>/` with their original filenames.
    Subdir per mailbox prevents collisions across accounts.
    """
    adapter = HimalayaAdapter(settings)
    folder = mailbox.gmail_archive_folder
    rows = settings.triage.viewport_rows

    base_dest = _resolve_download_dest(settings)
    mailbox_dest = base_dest / mailbox.name
    mailbox_dest.mkdir(parents=True, exist_ok=True)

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

        def _download_current(idx: int, full: bool) -> tuple[bool, str]:
            env = envelopes[idx]
            try:
                if full:
                    downloaded = _download_remaining(adapter, env, mailbox_dest)
                else:
                    downloaded = _download_pdf_only(adapter, env, mailbox_dest)
            except MailAdapterError as exc:
                return False, str(exc)
            items[idx] = _format_envelope(env, downloaded=True)
            if not downloaded:
                return True, "aucun autre fichier" if full else "aucun PDF"
            return True, ", ".join(p.name for p in downloaded)

        result = _run_triage_menu(
            items,
            title,
            rows,
            on_act_current=_grab_current,
            on_read_current=_read_current,
            on_download_current=_download_current,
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

        def _grab_one(env: EmailEnvelope) -> tuple[EmailEnvelope, str | None, str | None, list[Path]]:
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

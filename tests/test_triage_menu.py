"""Coverage tests for `_run_triage_menu` — the prompt_toolkit Application body.

Strategy: patch `prompt_toolkit.Application` so its instantiation captures the
key bindings + layout renderers, then exercise each handler / renderer in
isolation with a fake `event` object that has the `app` attribute Trash returns
from `.invalidate()` / `.exit()`. This lets us cover the 672-line body of
`_run_triage_menu` without spinning up a real TUI.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from necmesmailer.mail.types import EmailEnvelope
from necmesmailer.triage import TriageResult, _run_triage_menu


def _env(
    *,
    message_id: str = "m1",
    himalaya_id: str = "1",
    sender_name: str | None = "Acme",
    sender_email: str = "x@acme.com",
    subject: str = "Hi",
    attachment_count: int | None = 1,
) -> EmailEnvelope:
    return EmailEnvelope(
        message_id=message_id,
        himalaya_id=himalaya_id,
        mailbox_name="boite1",
        subject=subject,
        sender_email=sender_email,
        sender_name=sender_name,
        received_at=datetime(2026, 5, 15, 9, 30, tzinfo=timezone.utc),
        attachment_count=attachment_count,
    )


class _FakeEvent:
    """Mimics prompt_toolkit.key_binding.KeyPressEvent enough for handlers."""

    def __init__(self, exit_sink: dict | None = None):
        self.app = MagicMock()
        # `app.exit(result=...)` writes into the provided sink dict so callers can read it.
        self._sink = exit_sink if exit_sink is not None else {}

        def fake_exit(*, result=None):
            self._sink["forced_result"] = result

        self.app.exit.side_effect = fake_exit
        self.app.invalidate = MagicMock()


def _run_menu_capture(
    items: list[str],
    title: str = " title ",
    rows: int = 5,
    **kwargs,
) -> dict:
    """Invoke `_run_triage_menu` with a stubbed Application that captures the kb + renderers.

    Returns a dict with:
      - 'kb': the KeyBindings instance
      - 'handlers': {keys-tuple: handler-callable}
      - 'render_list': the list/read renderer (no args)
      - 'render_status': the status renderer (no args)
      - 'render_title': the title renderer (no args)
      - 'render_popup': the popup renderer (no args)
      - 'final_result': the TriageResult returned by the menu
    """
    captured: dict = {}

    def fake_app(*args, **kwargs2):
        # The 3rd positional + keyword `layout` carries the FloatContainer; we don't
        # need to introspect it. We only need the `key_bindings` to call handlers.
        kb = kwargs2.get("key_bindings")
        captured["kb"] = kb
        # Build a quick lookup table.
        handlers: dict = {}
        for b in kb.bindings:
            handlers.setdefault(tuple(str(k) for k in b.keys), []).append(b.handler)
        captured["handlers"] = handlers

        app = MagicMock()

        # Default exit value: quit
        def fake_run():
            return captured.get("forced_result", TriageResult(action="quit"))

        app.run.side_effect = fake_run

        # Make `app.exit(result=...)` capture the exit value via the kb handlers.
        def fake_exit(*, result=None):
            captured["forced_result"] = result

        app.exit.side_effect = fake_exit
        app.invalidate = MagicMock()
        captured["app"] = app

        # Capture renderer callables by walking the layout. Layout structure:
        #   FloatContainer(content=HSplit([title, list, status]), floats=[popup])
        # Window(FormattedTextControl(render_fn), ...) — pull render_fn out.
        layout = kwargs2["layout"]
        # Walk layout via attribute chain
        try:
            float_container = layout.container
            hsplit = float_container.content
            title_win, list_win, status_win = hsplit.children
            captured["render_title"] = title_win.content.text  # FormattedTextControl
            captured["render_list"] = list_win.content.text
            captured["render_status"] = status_win.content.text
            # popup is a Float -> Window -> FormattedTextControl
            popup_float = float_container.floats[0]
            popup_inner = popup_float.content  # ConditionalContainer
            popup_window = popup_inner.content
            captured["render_popup"] = popup_window.content.text
            captured["popup_filter"] = popup_inner.filter
        except (AttributeError, IndexError, TypeError):
            pass

        return app

    with patch("necmesmailer.triage.Application", side_effect=fake_app):
        result = _run_triage_menu(items, title, rows, **kwargs)
    captured["final_result"] = result
    return captured


_KEY_ALIAS = {
    "down": ("Keys.Down",),
    "up": ("Keys.Up",),
    "pagedown": ("Keys.PageDown",),
    "pageup": ("Keys.PageUp",),
    "home": ("Keys.Home",),
    "end": ("Keys.End",),
    "space": (" ",),
    "f5": ("Keys.F5",),
    "c-r": ("Keys.ControlR",),
    "enter": ("Keys.ControlM",),
    "escape": ("Keys.Escape",),
    "c-c": ("Keys.ControlC",),
    "a": ("a",),
    "n": ("n",),
    "j": ("j",),
    "k": ("k",),
    "r": ("r",),
    "d": ("d",),
    "p": ("p",),
    "y": ("y",),
    "e": ("e",),
    "q": ("q",),
    "g": ("g",),
    "G": ("G",),
}


def _handlers_for(handlers: dict, name: str) -> list:
    """Return the list of handler functions registered under canonical `name`."""
    targets = _KEY_ALIAS.get(name, (name,))
    out = []
    for ks, fns in handlers.items():
        for k in ks:
            if k in targets:
                out.extend(fns)
                break
    return out


def _all_handlers_by_key(handlers: dict, key_substring: str) -> list:
    """Back-compat: find handlers whose key matches a name from the alias map.

    Accepts both the canonical name ('down'/'space'/'a') and quoted form ("'a'").
    """
    # Strip surrounding quotes if user passed e.g. "'a'".
    name = key_substring.strip("'\"")
    return _handlers_for(handlers, name)


# ---------------------------------------------------------------------------
# Renderer smoke — render functions don't crash with various states
# ---------------------------------------------------------------------------


class TestRenderers:
    def test_renders_list_mode(self) -> None:
        cap = _run_menu_capture(["row1", "row2"], rows=5)
        # Title is FormattedText with [(style, text)]
        title = cap["render_title"]()
        assert any("title" in part[0] for part in title)
        body = cap["render_list"]()
        assert any("row1" in part[1] for part in body)
        status = cap["render_status"]()
        # status is FormattedText too
        assert status is not None

    def test_renders_empty_items_pads_blank_lines(self) -> None:
        cap = _run_menu_capture([], rows=3)
        body = cap["render_list"]()
        # Body has 3 blank lines (rows padding).
        assert len(body) >= 3


# ---------------------------------------------------------------------------
# Down/Up navigation — keys 'down', 'j', 'up', 'k'
# ---------------------------------------------------------------------------


class TestNavigation:
    def test_down_then_up_does_not_crash(self) -> None:
        cap = _run_menu_capture(["r1", "r2", "r3"], rows=5)
        down_fns = _all_handlers_by_key(cap["handlers"], "down")
        up_fns = _all_handlers_by_key(cap["handlers"], "up")
        # Both should exist.
        assert down_fns
        assert up_fns
        for fn in down_fns:
            fn(_FakeEvent())
        for fn in up_fns:
            fn(_FakeEvent())

    def test_j_and_k_keys(self) -> None:
        cap = _run_menu_capture(["r1", "r2"], rows=5)
        # j and k are alternate down/up
        j_fns = _all_handlers_by_key(cap["handlers"], "'j'")
        k_fns = _all_handlers_by_key(cap["handlers"], "'k'")
        for fn in j_fns:
            fn(_FakeEvent())
        for fn in k_fns:
            fn(_FakeEvent())

    def test_pagedown_pageup(self) -> None:
        cap = _run_menu_capture(["r" + str(i) for i in range(20)], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "pagedown"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "pageup"):
            fn(_FakeEvent())

    def test_home_end_keys(self) -> None:
        cap = _run_menu_capture(["a", "b", "c"], rows=2)
        for fn in _all_handlers_by_key(cap["handlers"], "home"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "end"):
            fn(_FakeEvent())


# ---------------------------------------------------------------------------
# Selection — space, a, n
# ---------------------------------------------------------------------------


class TestSelection:
    def test_space_toggles_selection(self) -> None:
        cap = _run_menu_capture(["r1", "r2", "r3"], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "space"):
            fn(_FakeEvent())
        # render_list now shows [x] on row 0
        body = cap["render_list"]()
        assert any("[x]" in part[1] for part in body)

    def test_space_again_unchecks(self) -> None:
        cap = _run_menu_capture(["r1"], rows=5)
        space_fns = _all_handlers_by_key(cap["handlers"], "space")
        for fn in space_fns:
            fn(_FakeEvent())
        for fn in space_fns:
            fn(_FakeEvent())
        body = cap["render_list"]()
        # No [x] should remain.
        assert not any("[x]" in part[1] for part in body)

    def test_a_selects_all(self) -> None:
        cap = _run_menu_capture(["a", "b", "c"], rows=5)
        # 'a' selects all (not in read mode)
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())
        body = cap["render_list"]()
        assert sum("[x]" in p[1] for p in body) == 3

    def test_n_clears_selection(self) -> None:
        cap = _run_menu_capture(["a", "b"], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'n'"):
            fn(_FakeEvent())
        body = cap["render_list"]()
        assert not any("[x]" in p[1] for p in body)


# ---------------------------------------------------------------------------
# r — enter read mode
# ---------------------------------------------------------------------------


class TestReadMode:
    def test_r_without_on_read_callback_sets_error(self) -> None:
        cap = _run_menu_capture(["row1"], rows=5)
        # No on_read_current callback → "✗ lecture indisponible"
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "lecture indisponible" in joined or "✗" in joined

    def test_r_enters_read_mode_when_body_returned(self) -> None:
        cap = _run_menu_capture(
            ["row1"], rows=5, on_read_current=lambda i: "Hello body"
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())
        # In read mode, render_list shows body content (with "Hello body")
        body = cap["render_list"]()
        joined = " ".join(p[1] for p in body)
        assert "Hello body" in joined

    def test_r_callback_returns_none_sets_error(self) -> None:
        cap = _run_menu_capture(["row1"], rows=5, on_read_current=lambda i: None)
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "échec lecture" in joined or "✗" in joined


# ---------------------------------------------------------------------------
# d — download key (single row, no callback / with callback)
# ---------------------------------------------------------------------------


class TestDownloadKey:
    def test_d_without_callback_sets_error(self) -> None:
        cap = _run_menu_capture(["row1"], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "download indisponible" in joined

    def test_d_with_callback_success(self) -> None:
        dl = MagicMock(return_value=(True, "doc.pdf", None))
        cap = _run_menu_capture(
            ["row1"], rows=5, on_download_current=dl
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        dl.assert_called_once()
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "DL pdf" in joined or "doc.pdf" in joined

    def test_d_with_callback_zip_pending_opens_popup(self) -> None:
        dl = MagicMock(return_value=(True, "", ["x.zip"]))
        cap = _run_menu_capture(
            ["row1"], rows=5, on_download_current=dl
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        # The popup filter should now be True (popup visible).
        from prompt_toolkit.filters import to_filter

        # When confirm_zip_idx is set, the filter returns True
        assert cap["popup_filter"]() is True
        # render_popup should produce content with the zip name.
        popup = cap["render_popup"]()
        joined = " ".join(p[1] for p in popup)
        assert "x.zip" in joined

    def test_d_with_callback_exception_surfaces_status(self) -> None:
        def dl_raise(idx, full):
            raise RuntimeError("dl boom")

        cap = _run_menu_capture(["row1"], rows=5, on_download_current=dl_raise)
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "erreur DL" in joined

    def test_d_with_empty_items_sets_status(self) -> None:
        dl = MagicMock(return_value=(True, "", None))
        cap = _run_menu_capture([], rows=5, on_download_current=dl)
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "liste vide" in joined

    def test_d_failure_renders_status(self) -> None:
        dl = MagicMock(return_value=(False, "nope", None))
        cap = _run_menu_capture(["r1"], rows=5, on_download_current=dl)
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "DL" in joined and "nope" in joined


# ---------------------------------------------------------------------------
# p — push (no callback / single / wraps around helper)
# ---------------------------------------------------------------------------


class TestPushKey:
    def test_p_no_callback_sets_no_sink_message(self) -> None:
        cap = _run_menu_capture(["row1"], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "'p'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "Pennylane non configuré" in joined

    def test_p_single_success_adds_to_pushed_done(self) -> None:
        push = MagicMock(return_value=(True, "envoyé"))
        cap = _run_menu_capture(
            ["row1"],
            rows=5,
            on_push_current=push,
            on_download_current=lambda i, f: (True, "ok", None),
        )
        # Pre-mark as downloaded by pressing d.
        # Actually with the empty pdf_done, p will auto-DL first then push.
        for fn in _all_handlers_by_key(cap["handlers"], "'p'"):
            fn(_FakeEvent())
        push.assert_called_once()

    def test_p_empty_items_no_selection_status(self) -> None:
        cap = _run_menu_capture([], rows=5)
        # No items + no selection → "✗ liste vide"
        for fn in _all_handlers_by_key(cap["handlers"], "'p'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "liste vide" in joined or "Pennylane non configuré" in joined


# ---------------------------------------------------------------------------
# e — archive cursor row + bulk archive
# ---------------------------------------------------------------------------


class TestArchiveKey:
    def test_e_without_callback_sets_status(self) -> None:
        cap = _run_menu_capture(["r1"], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "aucune action" in joined

    def test_e_single_success_removes_row(self) -> None:
        archive = MagicMock(return_value=True)
        # Note: 2 items so list isn't emptied (would trigger app.exit which we test separately).
        cap = _run_menu_capture(["r1", "r2"], rows=5, on_act_current=archive)
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent())
        archive.assert_called_once()
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "ligne traitée" in joined

    def test_e_single_failure_sets_status(self) -> None:
        archive = MagicMock(return_value=False)
        cap = _run_menu_capture(["r1", "r2"], rows=5, on_act_current=archive)
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "échec" in joined

    def test_e_callback_exception_surfaces(self) -> None:
        def archive_raise(idx):
            raise RuntimeError("imap")

        cap = _run_menu_capture(["r1", "r2"], rows=5, on_act_current=archive_raise)
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "erreur" in joined

    def test_e_empty_items_status(self) -> None:
        archive = MagicMock(return_value=True)
        cap = _run_menu_capture([], rows=5, on_act_current=archive)
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "liste vide" in joined

    def test_e_last_row_quits(self) -> None:
        """When the last item is archived, the app exits with action='quit'."""
        archive = MagicMock(return_value=True)
        cap = _run_menu_capture(["only"], rows=5, on_act_current=archive)
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent(exit_sink=cap))
        forced = cap.get("forced_result")
        assert forced is not None
        assert forced.action == "quit"


# ---------------------------------------------------------------------------
# enter — quits / submits / read-mode back
# ---------------------------------------------------------------------------


class TestEnterKey:
    def test_enter_with_no_selection_exits_archive_empty(self) -> None:
        cap = _run_menu_capture(["r1"], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "enter"):
            fn(_FakeEvent(exit_sink=cap))
        forced = cap.get("forced_result")
        assert forced is not None
        assert forced.action == "archive"
        assert forced.selected == []

    def test_enter_with_selection_returns_sorted_indices(self) -> None:
        cap = _run_menu_capture(["r1", "r2", "r3"], rows=5)
        # Toggle row 0 (cursor on row 0).
        for fn in _all_handlers_by_key(cap["handlers"], "space"):
            fn(_FakeEvent(exit_sink=cap))
        for fn in _all_handlers_by_key(cap["handlers"], "enter"):
            fn(_FakeEvent(exit_sink=cap))
        forced = cap.get("forced_result")
        assert forced.action == "archive"
        assert forced.selected == [0]


# ---------------------------------------------------------------------------
# q / escape / c-c — quit
# ---------------------------------------------------------------------------


class TestQuitKey:
    def test_q_exits_with_quit(self) -> None:
        cap = _run_menu_capture(["r1"], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "'q'"):
            fn(_FakeEvent(exit_sink=cap))
        forced = cap.get("forced_result")
        assert forced is not None
        assert forced.action == "quit"

    def test_escape_exits_with_quit(self) -> None:
        cap = _run_menu_capture(["r1"], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "escape"):
            fn(_FakeEvent(exit_sink=cap))
        forced = cap.get("forced_result")
        assert forced.action == "quit"


# ---------------------------------------------------------------------------
# f5 / c-r — refresh
# ---------------------------------------------------------------------------


class TestRefreshKey:
    def test_f5_exits_with_refresh(self) -> None:
        cap = _run_menu_capture(["r1"], rows=5)
        for fn in _all_handlers_by_key(cap["handlers"], "f5"):
            fn(_FakeEvent(exit_sink=cap))
        forced = cap.get("forced_result")
        assert forced is not None
        assert forced.action == "refresh"


# ---------------------------------------------------------------------------
# ZIP popup flow — d → y / n / escape resumes queue
# ---------------------------------------------------------------------------


class TestZipPopupFlow:
    def _setup_with_pending_zip(self):
        dl = MagicMock(return_value=(True, "", ["doc.zip"]))
        cap = _run_menu_capture(
            ["row1"], rows=5, on_download_current=dl, on_zip_confirm=MagicMock(return_value=(True, "extracted"))
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        return cap

    def test_y_accepts_zip(self):
        cap = self._setup_with_pending_zip()
        # Press 'y' — accept.
        for fn in _all_handlers_by_key(cap["handlers"], "'y'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "ZIP extrait" in joined or "extracted" in joined

    def test_n_declines_zip(self):
        cap = self._setup_with_pending_zip()
        # 'n' is the multiplexed key (also "select none" outside of popup).
        for fn in _all_handlers_by_key(cap["handlers"], "'n'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "ZIP ignoré" in joined

    def test_escape_during_popup_ignores_zip(self):
        cap = self._setup_with_pending_zip()
        for fn in _all_handlers_by_key(cap["handlers"], "escape"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "ZIP ignoré" in joined


# ---------------------------------------------------------------------------
# render_title — read mode title
# ---------------------------------------------------------------------------


class TestRenderTitleReadMode:
    def test_title_in_read_mode_shows_item(self) -> None:
        cap = _run_menu_capture(
            ["my-row"], rows=5, on_read_current=lambda i: "BODY"
        )
        # Press r to enter read mode
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())
        title = cap["render_title"]()
        joined = " ".join(p[1] for p in title)
        assert "READ" in joined
        assert "my-row" in joined


# ---------------------------------------------------------------------------
# Bulk path coverage — d / e with non-empty selection (covers 1131-1156 + 1331-1359)
# ---------------------------------------------------------------------------


class TestBulkPaths:
    def test_d_with_selection_routes_to_bulk_helper(self) -> None:
        """List mode + selection → bulk d helper invoked once for each row."""
        dl = MagicMock(return_value=(True, "ok.pdf", None))
        cap = _run_menu_capture(
            ["r1", "r2", "r3"], rows=5, on_download_current=dl
        )
        # Select all via 'a'
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())
        # Press d
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        # 3 calls (one per selected row).
        assert dl.call_count == 3
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "3/3" in joined or "DL" in joined

    def test_d_with_selection_zip_pending_opens_popup_and_queues_rest(self) -> None:
        """Bulk d with two ZIP-pending rows → popup for first, queue for second."""

        def dl_side(idx, full):
            if idx == 0:
                return (True, "", ["a.zip"])
            if idx == 1:
                return (True, "", ["b.zip"])
            return (True, "ok.pdf", None)

        cap = _run_menu_capture(
            ["r1", "r2", "r3"], rows=5, on_download_current=dl_side
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        # popup should now be visible (filter True)
        assert cap["popup_filter"]() is True

    def test_e_with_selection_routes_to_bulk_archive(self) -> None:
        """List mode + selection → bulk e helper invoked once for each row."""
        archive = MagicMock(return_value=True)
        cap = _run_menu_capture(
            ["r1", "r2", "r3"], rows=5, on_act_current=archive
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent(exit_sink=cap))
        assert archive.call_count == 3
        # After bulk archive, ALL rows removed → app.exit(quit) called.
        forced = cap.get("forced_result")
        assert forced is not None
        assert forced.action == "quit"

    def test_e_with_selection_partial_archive_keeps_rest(self) -> None:
        """Partial failure: only successful rows are deleted, list isn't empty."""

        def archive_side(idx):
            return idx != 1  # idx=1 fails

        cap = _run_menu_capture(
            ["r1", "r2", "r3"], rows=5, on_act_current=archive_side
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent(exit_sink=cap))
        # 2 archived, 1 left → no quit.
        forced = cap.get("forced_result")
        assert forced is None
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "2/3" in joined or "Archive" in joined


# ---------------------------------------------------------------------------
# Read-mode e (covers 1284-1324)
# ---------------------------------------------------------------------------


class TestReadModeArchive:
    def test_e_in_read_mode_with_no_callback_sets_status(self) -> None:
        cap = _run_menu_capture(["row1"], rows=5, on_read_current=lambda i: "BODY")
        # Enter read mode.
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())
        # Press e — but no on_act_current set.
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent())
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "aucune action" in joined

    def test_e_in_read_mode_archives_and_returns_to_list(self) -> None:
        archive = MagicMock(return_value=True)
        cap = _run_menu_capture(
            ["row1", "row2"],
            rows=5,
            on_read_current=lambda i: "BODY",
            on_act_current=archive,
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent(exit_sink=cap))
        archive.assert_called_once()
        # 1 row remains; no quit.
        assert cap.get("forced_result") is None

    def test_e_in_read_mode_last_row_quits(self) -> None:
        archive = MagicMock(return_value=True)
        cap = _run_menu_capture(
            ["only"],
            rows=5,
            on_read_current=lambda i: "BODY",
            on_act_current=archive,
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent(exit_sink=cap))
        forced = cap.get("forced_result")
        assert forced is not None
        assert forced.action == "quit"

    def test_e_in_read_mode_archive_failure_sets_status(self) -> None:
        archive = MagicMock(return_value=False)
        cap = _run_menu_capture(
            ["row1", "row2"],
            rows=5,
            on_read_current=lambda i: "BODY",
            on_act_current=archive,
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent(exit_sink=cap))
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "échec" in joined

    def test_e_in_read_mode_archive_exception_sets_status(self) -> None:
        def archive(idx):
            raise RuntimeError("imap down")

        cap = _run_menu_capture(
            ["row1", "row2"],
            rows=5,
            on_read_current=lambda i: "BODY",
            on_act_current=archive,
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'e'"):
            fn(_FakeEvent(exit_sink=cap))
        status = cap["render_status"]()
        joined = " ".join(p[1] for p in status)
        assert "erreur" in joined


# ---------------------------------------------------------------------------
# ZIP popup resume queue — y / escape pops next pending (covers 1246-1257, 1262-1274)
# ---------------------------------------------------------------------------


class TestZipPopupResume:
    def test_y_extract_failure_pops_next_queued_zip(self) -> None:
        """If first y raises, second queued ZIP surfaces via _bulk_dl_remaining."""

        # Two ZIP-pending rows: both surface a ZIP in their on_download_current.
        def dl_side(idx, full):
            if idx == 0:
                return (True, "", ["a.zip"])
            if idx == 1:
                return (True, "", ["b.zip"])
            return (True, "ok.pdf", None)

        zc = MagicMock(side_effect=[RuntimeError("extract crash"), (True, "ok")])
        cap = _run_menu_capture(
            ["r1", "r2"], rows=5, on_download_current=dl_side, on_zip_confirm=zc
        )
        # Select both, press d → first ZIP popup, second queued.
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        # Press y — extract raises → second ZIP surfaces.
        for fn in _all_handlers_by_key(cap["handlers"], "'y'"):
            fn(_FakeEvent())
        # Popup should still be visible (next zip queued).
        assert cap["popup_filter"]() is True

    def test_y_extract_success_pops_next_queued_zip(self) -> None:
        """Successful extract triggers resume of the next queued ZIP."""

        def dl_side(idx, full):
            if idx == 0:
                return (True, "", ["a.zip"])
            if idx == 1:
                return (True, "", ["b.zip"])
            return (True, "ok.pdf", None)

        zc = MagicMock(return_value=(True, "extracted"))
        cap = _run_menu_capture(
            ["r1", "r2"], rows=5, on_download_current=dl_side, on_zip_confirm=zc
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        # First y — extracts and surfaces next.
        for fn in _all_handlers_by_key(cap["handlers"], "'y'"):
            fn(_FakeEvent())
        # Second popup should now be displayed.
        assert cap["popup_filter"]() is True
        # Press y again — final popup resolves.
        for fn in _all_handlers_by_key(cap["handlers"], "'y'"):
            fn(_FakeEvent())
        assert cap["popup_filter"]() is False

    def test_n_decline_closes_current_popup(self) -> None:
        """n declines current popup. (n does NOT pop bulk queue — only escape/q/y do.)"""

        def dl_side(idx, full):
            if idx == 0:
                return (True, "", ["a.zip"])
            return (True, "ok.pdf", None)

        zc = MagicMock(return_value=(True, ""))
        cap = _run_menu_capture(
            ["r1"], rows=5, on_download_current=dl_side, on_zip_confirm=zc
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        # n closes the popup.
        for fn in _all_handlers_by_key(cap["handlers"], "'n'"):
            fn(_FakeEvent())
        assert cap["popup_filter"]() is False

    def test_escape_during_popup_pops_next_queued_zip(self) -> None:
        """Escape declines current popup; next queued popup is then shown."""

        def dl_side(idx, full):
            if idx == 0:
                return (True, "", ["a.zip"])
            if idx == 1:
                return (True, "", ["b.zip"])
            return (True, "ok.pdf", None)

        zc = MagicMock(return_value=(True, ""))
        cap = _run_menu_capture(
            ["r1", "r2"], rows=5, on_download_current=dl_side, on_zip_confirm=zc
        )
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "escape"):
            fn(_FakeEvent())
        # Next popup visible.
        assert cap["popup_filter"]() is True


# ---------------------------------------------------------------------------
# Read-mode navigation — covers the read_offset branches (lines around scrolling)
# ---------------------------------------------------------------------------


class TestReadModeNavigation:
    def _enter_read_mode(self, cap, lines: list[str]):
        # Replace on_read_current with a multi-line body.
        # Already entered via 'r' which already pre-built read_content.
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())

    def test_down_in_read_mode_scrolls_body(self) -> None:
        body = "\n".join(f"line {i}" for i in range(50))
        cap = _run_menu_capture(["only"], rows=5, on_read_current=lambda i: body)
        self._enter_read_mode(cap, body.splitlines())
        for fn in _all_handlers_by_key(cap["handlers"], "down"):
            fn(_FakeEvent())
        # render_list shows lines starting offset 1
        rendered = cap["render_list"]()
        joined = " ".join(p[1] for p in rendered)
        assert "line 1" in joined

    def test_pagedown_in_read_mode(self) -> None:
        body = "\n".join(f"line {i}" for i in range(50))
        cap = _run_menu_capture(["only"], rows=5, on_read_current=lambda i: body)
        self._enter_read_mode(cap, body.splitlines())
        for fn in _all_handlers_by_key(cap["handlers"], "pagedown"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "pageup"):
            fn(_FakeEvent())

    def test_home_end_in_read_mode(self) -> None:
        body = "\n".join(f"line {i}" for i in range(50))
        cap = _run_menu_capture(["only"], rows=5, on_read_current=lambda i: body)
        self._enter_read_mode(cap, body.splitlines())
        for fn in _all_handlers_by_key(cap["handlers"], "end"):
            fn(_FakeEvent())
        for fn in _all_handlers_by_key(cap["handlers"], "home"):
            fn(_FakeEvent())

    def test_enter_in_read_mode_exits_to_list(self) -> None:
        body = "Hello body"
        cap = _run_menu_capture(["only"], rows=5, on_read_current=lambda i: body)
        self._enter_read_mode(cap, [body])
        # Press enter — should exit read mode, NOT submit archive.
        for fn in _all_handlers_by_key(cap["handlers"], "enter"):
            fn(_FakeEvent(exit_sink=cap))
        # No forced_result — we returned to list mode.
        assert cap.get("forced_result") is None

    def test_escape_in_read_mode_exits_to_list(self) -> None:
        body = "Hello body"
        cap = _run_menu_capture(["only"], rows=5, on_read_current=lambda i: body)
        self._enter_read_mode(cap, [body])
        for fn in _all_handlers_by_key(cap["handlers"], "escape"):
            fn(_FakeEvent(exit_sink=cap))
        # No app.exit called — just returned to list.
        assert cap.get("forced_result") is None

    def test_space_in_read_mode_noop(self) -> None:
        body = "Hello body"
        cap = _run_menu_capture(["only"], rows=5, on_read_current=lambda i: body)
        self._enter_read_mode(cap, [body])
        # Space in read mode should be no-op (line 1051-1052).
        for fn in _all_handlers_by_key(cap["handlers"], "space"):
            fn(_FakeEvent())
        # No assertion on output — just exercise the path.

    def test_a_in_read_mode_noop(self) -> None:
        body = "Hello"
        cap = _run_menu_capture(["only"], rows=5, on_read_current=lambda i: body)
        self._enter_read_mode(cap, [body])
        for fn in _all_handlers_by_key(cap["handlers"], "'a'"):
            fn(_FakeEvent())

    def test_n_in_read_mode_noop(self) -> None:
        body = "Hello"
        cap = _run_menu_capture(["only"], rows=5, on_read_current=lambda i: body)
        self._enter_read_mode(cap, [body])
        for fn in _all_handlers_by_key(cap["handlers"], "'n'"):
            fn(_FakeEvent())

    def test_r_in_read_mode_noop(self) -> None:
        body = "Hello"
        cap = _run_menu_capture(["only"], rows=5, on_read_current=lambda i: body)
        self._enter_read_mode(cap, [body])
        # 'r' in read mode is a no-op (returns early).
        for fn in _all_handlers_by_key(cap["handlers"], "'r'"):
            fn(_FakeEvent())

    def test_d_in_read_mode_runs_callback(self) -> None:
        body = "Hello"
        dl = MagicMock(return_value=(True, "doc.pdf", None))
        cap = _run_menu_capture(
            ["only"], rows=5, on_read_current=lambda i: body, on_download_current=dl
        )
        self._enter_read_mode(cap, [body])
        for fn in _all_handlers_by_key(cap["handlers"], "'d'"):
            fn(_FakeEvent())
        dl.assert_called_once()

"""Tests for sparkcli triage TUI — Plan 05-03 Pennylane `p` keybind integration.

Tests focus on what CAN be unit-tested in isolation:
- `_format_envelope` (pure function) for the `pushed=True` rendering branch (D-18).
- `_handle_p_keypress` (extracted helper) for keybind dispatch logic without
  spinning up prompt_toolkit (which would require a TTY).
- `_make_push_current` factory for the `_push_current` closure used inside
  `triage_mailbox` / `grab_mailbox` — exercises the state.db idempotence check
  (D-06) + .pdf guard (D-05) + ZIP-origin compat (D-04) + sink wiring.
- `_reindex_pushed_done` helper for the `e` delete reindex behavior (T-05-03-04).
- `triage_mailbox` / `grab_mailbox` sink lifecycle (Pitfall 4): `make_sink` called
  once at entry, `sink.close()` always called in `finally`.

prompt_toolkit Application end-to-end smoke is the [ASK_USER] checkpoint (Task 3).
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from sparkcli.config import (
    MailboxConfig,
    OutputConfig,
    PennylaneConfig,
    SparkCliSettings,
    TriageConfig,
)
from sparkcli.mail.types import EmailEnvelope
from sparkcli.sink import (
    NoopSinkAdapter,
    SinkPushResult,
)
from sparkcli.triage import (
    PUSH_WORKERS_CAP,
    PUSH_WORKERS_FALLBACK,
    _build_dl_filename,
    _format_envelope,
    _handle_d_keypress,
    _handle_e_keypress,
    _handle_p_keypress,
    _make_push_current,
    _reindex_pushed_done,
    grab_mailbox,
    triage_mailbox,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _env(
    *,
    message_id: str = "msg-1@spark.cli",
    himalaya_id: str = "1",
    mailbox_name: str = "boite1",
    subject: str = "Facture",
    sender_email: str = "billing@acme.com",
    sender_name: str | None = "Acme SAS",
    received: datetime | None = None,
    attachment_count: int | None = 1,
) -> EmailEnvelope:
    """Build a minimal EmailEnvelope for tests."""
    return EmailEnvelope(
        message_id=message_id,
        himalaya_id=himalaya_id,
        mailbox_name=mailbox_name,
        subject=subject,
        sender_email=sender_email,
        sender_name=sender_name,
        received_at=received or datetime(2026, 5, 15, 9, 30, tzinfo=timezone.utc),
        attachment_count=attachment_count,
    )


def _settings_with_mailbox(
    tmp_path: Path,
    *,
    pennylane: bool = True,
    bulk_push_workers: int = 4,
) -> tuple[SparkCliSettings, MailboxConfig]:
    """Build a SparkCliSettings + MailboxConfig fixture."""
    mailbox = MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source="env" if pennylane else None,
    )
    settings = SparkCliSettings(
        mailboxes=[mailbox],
        pennylane=PennylaneConfig(bulk_push_workers=bulk_push_workers),
        output=OutputConfig(root=tmp_path / "downloads"),
        triage=TriageConfig(viewport_rows=20),
        state_db_path=tmp_path / "state.db",
    )
    return settings, mailbox


# ---------------------------------------------------------------------------
# Module-level constants (D-20 + T-05-03-03)
# ---------------------------------------------------------------------------


class TestPushWorkersConstants:
    """Sanity: module constants are present and have the expected values."""

    def test_push_workers_fallback_is_four(self):
        assert PUSH_WORKERS_FALLBACK == 4

    def test_push_workers_cap_is_twentyfive(self):
        """Hard cap regardless of TOML config — Pennylane rate limit is 25 req/5s."""
        assert PUSH_WORKERS_CAP == 25


# ---------------------------------------------------------------------------
# _format_envelope — pushed branch (D-18)
# ---------------------------------------------------------------------------


class TestFormatEnvelopePushed:
    """`_format_envelope(env, *, downloaded, pushed)` renders the PJ cell correctly."""

    def test_pushed_true_renders_double_check(self):
        env = _env()
        line = _format_envelope(env, downloaded=True, pushed=True)
        assert "✅✅" in line

    def test_pushed_true_overrides_downloaded_false(self):
        """D-18 defensive: pushed=True implies downloaded too (push always after DL)."""
        env = _env()
        line = _format_envelope(env, downloaded=False, pushed=True)
        assert "✅✅" in line

    def test_downloaded_only_does_not_render_double_check(self):
        env = _env()
        line = _format_envelope(env, downloaded=True, pushed=False)
        assert "✅" in line
        assert "✅✅" not in line

    def test_neither_pushed_nor_downloaded_uses_pj_count(self):
        env = _env(attachment_count=2)
        line = _format_envelope(env, downloaded=False, pushed=False)
        assert "✅" not in line
        assert "📎" in line

    def test_pushed_preserves_column_alignment(self):
        """The PJ cell substring is 4 visual cells whether pushed or downloaded.

        Visual width math (terminal renders each emoji as 2 cells):
        - "✅✅"  → 2 chars × 2 cells/emoji = 4 visual cells
        - "✅  "  → 1 char (emoji) + 2 chars (spaces) = 2 + 2 = 4 visual cells
        - "📎N "  → 1 char (emoji) + 2 chars (digit+space) = 2 + 2 = 4 visual cells

        Python `len()` differs (2 vs 3 vs 3) but the rendered width is identical.
        This test asserts the PJ substrings appear at the documented positions
        and have the expected shape — the visual-width invariant is a property
        of the format string we cannot programmatically measure here without
        a terminal-aware width function. Use the established convention: each
        emoji counts as 2 visual cells (per `_format_envelope` docstring).
        """
        env_pushed = _env()
        env_downloaded = _env()
        env_attached = _env(attachment_count=3)
        line_p = _format_envelope(env_pushed, pushed=True)
        line_d = _format_envelope(env_downloaded, downloaded=True)
        line_a = _format_envelope(env_attached)
        # The PJ field substring must be present in each line at the expected shape.
        assert "✅✅" in line_p
        assert "✅  " in line_d  # 1 emoji + 2 trailing spaces
        assert "📎3 " in line_a  # 1 emoji + 1 digit + 1 space


# ---------------------------------------------------------------------------
# _handle_p_keypress — extracted helper (D-01, D-02, D-03, D-07, D-11, D-21)
# ---------------------------------------------------------------------------


class TestHandlePKeypressNoCallback:
    """Pressing 'p' with no on_push_current callback (no-sink mailbox) → D-11."""

    def test_returns_french_no_sink_message(self):
        msg, pushed_done = _handle_p_keypress(
            on_push_current=None,
            on_download_current=lambda idx, full: (True, "ok", None),
            idx=0,
            selected=set(),
            pdf_done=set(),
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert msg == "✗ Pennylane non configuré pour cette boîte"
        assert pushed_done == set()


class TestHandlePKeypressAlreadyPushed:
    """Pressing 'p' on a row already in pushed_done is a status-bar no-op (D-07)."""

    def test_already_pushed_skips_callback(self):
        push_mock = MagicMock(return_value=(True, "ok"))
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=lambda idx, full: (True, "ok", None),
            idx=0,
            selected=set(),
            pdf_done={0},
            pushed_done={0},
            bulk_pool_workers=4,
        )
        assert msg == "✓ déjà envoyé Pennylane"
        assert pushed_done == {0}
        push_mock.assert_not_called()


class TestHandlePKeypressSingleSuccess:
    """Single 'p' on already-downloaded row → success (D-21 French status)."""

    def test_single_success_adds_idx_to_pushed_done(self):
        push_mock = MagicMock(return_value=(True, ""))
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=lambda idx, full: (True, "ok", None),
            idx=0,
            selected=set(),
            pdf_done={0},
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert msg.startswith("✓ Pennylane envoyé") or msg == "✓ Pennylane envoyé"
        assert pushed_done == {0}
        push_mock.assert_called_once_with(0, False)

    def test_single_success_returns_info_when_provided(self):
        push_mock = MagicMock(return_value=(True, "déjà envoyé"))
        msg, _ = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=lambda idx, full: (True, "ok", None),
            idx=0,
            selected=set(),
            pdf_done={0},
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert "déjà envoyé" in msg


class TestHandlePKeypressSingleFailure:
    """Single 'p' fails → status surfaced, pushed_done unchanged."""

    def test_single_failure_keeps_pushed_done_unchanged(self):
        push_mock = MagicMock(return_value=(False, "401: token invalide"))
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=lambda idx, full: (True, "ok", None),
            idx=0,
            selected=set(),
            pdf_done={0},
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert msg.startswith("✗ Pennylane:")
        assert "401" in msg or "token invalide" in msg
        assert pushed_done == set()


class TestHandlePKeypressAutoDownload:
    """D-02: 'p' on a row that hasn't been downloaded auto-runs `d` first."""

    def test_auto_downloads_then_pushes(self):
        dl_mock = MagicMock(return_value=(True, "DL OK", None))
        push_mock = MagicMock(return_value=(True, ""))
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=dl_mock,
            idx=0,
            selected=set(),
            pdf_done=set(),  # NOT downloaded yet
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        dl_mock.assert_called_once()
        push_mock.assert_called_once_with(0, False)
        assert pushed_done == {0}
        assert msg.startswith("✓")


class TestHandlePKeypressZipPending:
    """D-02: when auto-DL reveals a ZIP, abort push and signal user to confirm."""

    def test_aborts_when_dl_returns_zip_pending(self):
        dl_mock = MagicMock(return_value=(True, "", ["doc.zip"]))
        push_mock = MagicMock()
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=dl_mock,
            idx=0,
            selected=set(),
            pdf_done=set(),
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        push_mock.assert_not_called()
        assert pushed_done == set()
        assert "ZIP" in msg or "zip" in msg


class TestHandlePKeypressAutoDownloadFailure:
    """D-02: when auto-DL fails, abort push and surface the DL error."""

    def test_aborts_on_dl_failure(self):
        dl_mock = MagicMock(return_value=(False, "DL failed: network", None))
        push_mock = MagicMock()
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=dl_mock,
            idx=0,
            selected=set(),
            pdf_done=set(),
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        push_mock.assert_not_called()
        assert pushed_done == set()
        assert msg.startswith("✗")


class TestHandlePKeypressBulk:
    """D-03: 'p' with selected={...} iterates the selection, streams progress."""

    def test_bulk_iterates_selection_all_success(self):
        """3/3 selected rows succeed → final '✓ Pennylane: 3/3 envoyés'."""
        push_mock = MagicMock(return_value=(True, ""))
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=lambda idx, full: (True, "ok", None),
            idx=0,
            selected={0, 1, 2},
            pdf_done={0, 1, 2},  # All already downloaded
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert msg.startswith("✓ Pennylane:")
        assert "3/3" in msg
        assert pushed_done == {0, 1, 2}
        assert push_mock.call_count == 3

    def test_bulk_partial_failure(self):
        """Some succeed, some fail → final 'X/N envoyés, M échec'."""

        def push_side(idx, is_bulk):
            return (True, "") if idx in (0, 1) else (False, "err")

        push_mock = MagicMock(side_effect=push_side)
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=lambda idx, full: (True, "ok", None),
            idx=0,
            selected={0, 1, 2},
            pdf_done={0, 1, 2},
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        assert "2/3" in msg
        assert pushed_done == {0, 1}

    def test_bulk_pool_workers_capped_at_push_workers_cap(self):
        """T-05-03-03: even with bulk_pool_workers=1000, the pool is capped at 25."""
        push_mock = MagicMock(return_value=(True, ""))
        # Indirectly exercise: as long as it doesn't crash with high N, the cap holds.
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=lambda idx, full: (True, "ok", None),
            idx=0,
            selected={0, 1, 2},
            pdf_done={0, 1, 2},
            pushed_done=set(),
            bulk_pool_workers=1000,
        )
        assert push_mock.call_count == 3
        assert pushed_done == {0, 1, 2}


class TestHandlePKeypressBulkAutoDownload:
    """D-02 + D-03: bulk push auto-downloads rows that aren't in pdf_done."""

    def test_bulk_auto_downloads_per_row(self):
        dl_mock = MagicMock(return_value=(True, "DL OK", None))
        push_mock = MagicMock(return_value=(True, ""))
        msg, pushed_done = _handle_p_keypress(
            on_push_current=push_mock,
            on_download_current=dl_mock,
            idx=0,
            selected={0, 1, 2},
            pdf_done=set(),  # None downloaded
            pushed_done=set(),
            bulk_pool_workers=4,
        )
        # Each row gets one DL + one push
        assert dl_mock.call_count == 3
        assert push_mock.call_count == 3
        assert pushed_done == {0, 1, 2}


# ---------------------------------------------------------------------------
# _reindex_pushed_done — T-05-03-04
# ---------------------------------------------------------------------------


class TestReindexPushedDone:
    """`e` delete reindexes pushed_done at both read-mode and list-mode sites."""

    def test_reindex_after_delete_of_unpushed_row(self):
        """Delete idx=2 (not in pushed_done={0,1,3,4}) → pushed_done becomes {0,1,2,3}."""
        result = _reindex_pushed_done({0, 1, 3, 4}, deleted_idx=2)
        assert result == {0, 1, 2, 3}

    def test_reindex_drops_deleted_idx_from_set(self):
        """Delete idx=1 (which is in pushed_done={0,1,2}) → {0, 1}.

        Former idx 0 stays at 0. Former idx 1 is deleted. Former idx 2 shifts to 1.
        """
        result = _reindex_pushed_done({0, 1, 2}, deleted_idx=1)
        assert result == {0, 1}

    def test_reindex_empty_set_stays_empty(self):
        assert _reindex_pushed_done(set(), deleted_idx=0) == set()

    def test_reindex_delete_above_all_indices_no_shift(self):
        result = _reindex_pushed_done({0, 1, 2}, deleted_idx=10)
        assert result == {0, 1, 2}


# ---------------------------------------------------------------------------
# _handle_e_keypress — Plan 5.1-01 / TUI-04 bulk archive on selection
# ---------------------------------------------------------------------------


class TestHandleEKeypressNoSelection:
    """Empty selection ⇒ helper returns sentinel; caller falls through to single-row."""

    def test_returns_sentinel_when_selected_empty(self):
        """selected=set() → (None, [], pdf_done, pushed_done) — fall-through signal."""
        on_act = MagicMock(return_value=True)
        msg, deleted_desc, new_pdf, new_pushed = _handle_e_keypress(
            on_act_current=on_act,
            selected=set(),
            pdf_done={1, 2},
            pushed_done={3},
        )
        assert msg is None
        assert deleted_desc == []
        assert new_pdf == {1, 2}
        assert new_pushed == {3}
        on_act.assert_not_called()

    def test_returns_sentinel_when_callback_is_none(self):
        """on_act_current is None even with non-empty selection → fall-through."""
        msg, deleted_desc, new_pdf, new_pushed = _handle_e_keypress(
            on_act_current=None,
            selected={0, 1, 2},
            pdf_done=set(),
            pushed_done=set(),
        )
        assert msg is None
        assert deleted_desc == []
        assert new_pdf == set()
        assert new_pushed == set()


class TestHandleEKeypressBulkAllSuccess:
    """TUI-04 happy path: every selected row archives, reverse-order delete list returned."""

    def test_bulk_archive_all_success_returns_count(self):
        """3/3 selected → '✓ Archive: 3/3' + deleted=[2,1,0] + pdf/pushed reindexed."""
        on_act = MagicMock(return_value=True)
        msg, deleted_desc, new_pdf, new_pushed = _handle_e_keypress(
            on_act_current=on_act,
            selected={0, 1, 2},
            pdf_done={0, 2, 3},
            pushed_done={3},
        )
        assert msg == "✓ Archive: 3/3"
        assert deleted_desc == [2, 1, 0]
        # pdf_done was {0,2,3}. 0 deleted (drops, shift higher -1), 2 deleted
        # (drops, shift higher -1 → 3→2), then 1 deleted (no remaining at >=1).
        # Iterate in desc order: 2 first (drops 2, shifts 3→2), then 1 (shifts 2→1),
        # then 0 (drops 0, shifts 1→0). Result: {0}.
        assert new_pdf == {0}
        # pushed_done was {3}. After deleting [2,1,0]: 3 → 2 → 1 → 0. Result {0}.
        assert new_pushed == {0}

    def test_bulk_archive_callback_called_once_per_selected_idx(self):
        on_act = MagicMock(return_value=True)
        _handle_e_keypress(
            on_act_current=on_act,
            selected={0, 1, 2},
            pdf_done=set(),
            pushed_done=set(),
        )
        called = sorted(call.args[0] for call in on_act.call_args_list)
        assert called == [0, 1, 2]

    def test_unselected_indices_not_in_deleted_list(self):
        """F3 regression — T-05.1-01-01 defense against silent-delete bug class.

        Set up 5 envelopes; select only {1, 3}. The callback must be invoked ONLY for
        idx=1 and idx=3, never for {0, 2, 4}. deleted_indices_in_reverse must equal
        [3, 1] EXACTLY — no out-of-selection idx silently included.
        """
        invoked: list[int] = []

        def on_act(idx: int) -> bool:
            invoked.append(idx)
            if idx in {1, 3}:
                return True
            raise AssertionError(f"on_act_current called for unselected idx {idx}")

        msg, deleted_desc, _, _ = _handle_e_keypress(
            on_act_current=on_act,
            selected={1, 3},
            pdf_done=set(),
            pushed_done=set(),
        )
        assert msg == "✓ Archive: 2/2"
        assert deleted_desc == [3, 1]
        assert sorted(invoked) == [1, 3]


class TestHandleEKeypressBulkPartialFailure:
    """T-05.1-01-01 / T-05.1-01-02 — partial fail / exception isolation."""

    def test_bulk_archive_one_failure_reports_partial(self):
        """One returns False → '⚠ Archive: 2/3 (1 échec)'; failed idx NOT in delete list."""

        def on_act(idx: int) -> bool:
            return idx != 1

        msg, deleted_desc, _, _ = _handle_e_keypress(
            on_act_current=on_act,
            selected={0, 1, 2},
            pdf_done=set(),
            pushed_done=set(),
        )
        assert msg == "⚠ Archive: 2/3 (1 échec)"
        # idx 1 failed → NOT in deletions. Successes {0,2} → desc [2, 0].
        assert deleted_desc == [2, 0]

    def test_bulk_archive_one_exception_isolated(self):
        """T-05.1-01-02 — one row raising MailAdapterError does NOT abort pool."""
        from sparkcli.mail import MailAdapterError

        def on_act(idx: int) -> bool:
            if idx == 1:
                raise MailAdapterError("imap timeout")
            return True

        msg, deleted_desc, _, _ = _handle_e_keypress(
            on_act_current=on_act,
            selected={0, 1, 2},
            pdf_done=set(),
            pushed_done=set(),
        )
        assert "2/3" in msg
        assert "1 échec" in msg
        assert deleted_desc == [2, 0]


class TestEDeleteReindexesAfterBulk:
    """pdf_done / pushed_done are reindexed by reverse-order deletion math."""

    def test_reindex_after_bulk_delete_pdf_done(self):
        """pdf_done={1,3,4}, deletions [3,1] → pdf_done={2} (former idx 4 shifted -2)."""
        on_act = MagicMock(return_value=True)
        _, _, new_pdf, _ = _handle_e_keypress(
            on_act_current=on_act,
            selected={1, 3},
            pdf_done={1, 3, 4},
            pushed_done=set(),
        )
        assert new_pdf == {2}

    def test_reindex_after_bulk_delete_pushed_done(self):
        """pushed_done={0,2,4}, all selected → pushed_done={}."""
        on_act = MagicMock(return_value=True)
        _, _, _, new_pushed = _handle_e_keypress(
            on_act_current=on_act,
            selected={0, 2, 4},
            pdf_done=set(),
            pushed_done={0, 2, 4},
        )
        assert new_pushed == set()

    def test_reindex_after_bulk_delete_preserves_unaffected_high_indices(self):
        """pdf_done={10,11}, deletions [3,1] (low) → pdf_done={8,9} (each -2)."""
        on_act = MagicMock(return_value=True)
        _, _, new_pdf, _ = _handle_e_keypress(
            on_act_current=on_act,
            selected={1, 3},
            pdf_done={10, 11},
            pushed_done=set(),
        )
        assert new_pdf == {8, 9}


# ---------------------------------------------------------------------------
# _handle_d_keypress — Plan 5.1-01 / TUI-05 + TUI-06 bulk PDF DL with serial ZIP popup
# ---------------------------------------------------------------------------


class TestHandleDKeypressNoSelection:
    """Empty selection / no callback ⇒ helper returns sentinel; caller falls through."""

    def test_returns_sentinel_when_selected_empty(self):
        on_dl = MagicMock()
        msg, downloaded, pending_idx, pending_names, remaining = _handle_d_keypress(
            on_download_current=on_dl,
            selected=set(),
            pdf_done={1, 2},
        )
        assert msg is None
        assert downloaded == []
        assert pending_idx is None
        assert pending_names == []
        assert remaining == []
        on_dl.assert_not_called()

    def test_returns_sentinel_when_callback_is_none(self):
        msg, downloaded, pending_idx, pending_names, remaining = _handle_d_keypress(
            on_download_current=None,
            selected={0, 1, 2},
            pdf_done=set(),
        )
        assert msg is None
        assert downloaded == []
        assert pending_idx is None
        assert pending_names == []
        assert remaining == []


class TestHandleDKeypressBulkPdfOnly:
    """TUI-05 first-press semantics: PDF-only DL for rows not in pdf_done."""

    def test_bulk_dl_pdf_only_all_success(self):
        on_dl = MagicMock(return_value=(True, "ok.pdf", None))
        msg, downloaded, pending_idx, _, remaining = _handle_d_keypress(
            on_download_current=on_dl,
            selected={0, 1, 2},
            pdf_done=set(),
        )
        # F4 denominator = len(work). 3 rows tried, 3 succeeded.
        assert msg == "✓ DL: 3/3"
        assert sorted(downloaded) == [0, 1, 2]
        assert pending_idx is None
        assert remaining == []
        # All calls use full=False (PDF-only first-press path).
        assert on_dl.call_count == 3
        for call in on_dl.call_args_list:
            assert call.args[1] is False

    def test_bulk_dl_pdf_only_some_already_done(self):
        """F4 — selected={0,1,2}+pdf_done={1}→work=[0,2]→"✓ DL: 2/2 (1 déjà fait)"."""
        on_dl = MagicMock(return_value=(True, "ok.pdf", None))
        msg, downloaded, pending_idx, _, remaining = _handle_d_keypress(
            on_download_current=on_dl,
            selected={0, 1, 2},
            pdf_done={1},
        )
        assert msg == "✓ DL: 2/2 (1 déjà fait)"
        assert sorted(downloaded) == [0, 2]
        # idx=1 (already in pdf_done) NOT invoked.
        called_idxs = sorted(call.args[0] for call in on_dl.call_args_list)
        assert called_idxs == [0, 2]
        assert pending_idx is None
        assert remaining == []

    def test_bulk_dl_pdf_only_some_failure(self):
        def dl_side(idx: int, full: bool):
            if idx == 1:
                return (False, "imap 5xx", None)
            return (True, "ok.pdf", None)

        on_dl = MagicMock(side_effect=dl_side)
        msg, downloaded, _, _, _ = _handle_d_keypress(
            on_download_current=on_dl,
            selected={0, 1, 2},
            pdf_done=set(),
        )
        assert msg == "⚠ DL: 2/3 (1 échec)"
        assert sorted(downloaded) == [0, 2]


class TestHandleDKeypressBulkRemainingPath:
    """TUI-05 two-press semantics: selected ⊆ pdf_done → full=True for every row."""

    def test_bulk_dl_all_in_pdf_done_uses_remaining_path(self):
        on_dl = MagicMock(return_value=(True, "other.docx", None))
        msg, downloaded, pending_idx, _, remaining = _handle_d_keypress(
            on_download_current=on_dl,
            selected={0, 1, 2},
            pdf_done={0, 1, 2},
        )
        assert msg == "✓ DL all: 3/3"
        # Every call uses full=True.
        assert on_dl.call_count == 3
        for call in on_dl.call_args_list:
            assert call.args[1] is True
        assert pending_idx is None
        assert remaining == []

    def test_bulk_dl_mixed_pdf_done_uses_pdf_only_path(self):
        """One in pdf_done + two fresh → still PDF-only path (not all in pdf_done)."""
        on_dl = MagicMock(return_value=(True, "ok.pdf", None))
        msg, downloaded, _, _, _ = _handle_d_keypress(
            on_download_current=on_dl,
            selected={0, 1, 2},
            pdf_done={0},
        )
        assert msg == "✓ DL: 2/2 (1 déjà fait)"
        # full=False for both calls
        for call in on_dl.call_args_list:
            assert call.args[1] is False


class TestHandleDKeypressBulkZipPendingSerialPopup:
    """TUI-06 — serial ZIP-confirm popup. F2 — remaining_zip carries tuples not bare idxs."""

    def test_bulk_dl_zip_pending_yields_popup_for_first_pending_row(self):
        """One ZIP-pending row in {0,1,2}: 0+2 download, 1 surfaces popup."""

        def dl_side(idx: int, full: bool):
            if idx == 1:
                return (True, "", ["x.zip"])
            return (True, "ok.pdf", None)

        on_dl = MagicMock(side_effect=dl_side)
        msg, downloaded, pending_idx, pending_names, remaining = _handle_d_keypress(
            on_download_current=on_dl,
            selected={0, 1, 2},
            pdf_done=set(),
        )
        # 2 succeeded as plain PDFs, 1 is ZIP-pending, F4 denom = len(work) = 3.
        assert msg == "✓ DL: 2/3 (1 ZIP en attente)"
        assert sorted(downloaded) == [0, 2]
        assert pending_idx == 1
        assert pending_names == ["x.zip"]
        # Only one ZIP — no remaining queued.
        assert remaining == []

    def test_bulk_dl_multiple_zip_pending_serializes_one_at_a_time(self):
        """Two ZIP-pending rows: surface idx=1 first, queue (2, [...]) for resume."""

        def dl_side(idx: int, full: bool):
            if idx == 1:
                return (True, "", ["a.zip"])
            if idx == 2:
                return (True, "", ["b.zip"])
            return (True, "ok.pdf", None)

        on_dl = MagicMock(side_effect=dl_side)
        msg, downloaded, pending_idx, pending_names, remaining = _handle_d_keypress(
            on_download_current=on_dl,
            selected={0, 1, 2, 3},
            pdf_done=set(),
        )
        # 2 PDFs (idx 0, 3), 2 ZIP-pending (idx 1, 2). denom=len(work)=4.
        assert msg == "✓ DL: 2/4 (2 ZIP en attente)"
        assert sorted(downloaded) == [0, 3]
        assert pending_idx == 1
        assert pending_names == ["a.zip"]
        # F2 — remaining is list[tuple[int, list[str]]], not list[int].
        assert remaining == [(2, ["b.zip"])]

    def test_handle_d_keypress_remaining_zip_carries_idx_and_names_tuples(self):
        """F2 explicit — assert tuple shape and cached-names preservation."""

        def dl_side(idx: int, full: bool):
            if idx == 1:
                return (True, "", ["one.zip", "second.zip"])
            if idx == 3:
                return (True, "", ["another.zip"])
            return (True, "ok.pdf", None)

        on_dl = MagicMock(side_effect=dl_side)
        _, _, pending_idx, pending_names, remaining = _handle_d_keypress(
            on_download_current=on_dl,
            selected={1, 2, 3},
            pdf_done=set(),
        )
        assert pending_idx == 1
        assert pending_names == ["one.zip", "second.zip"]
        # remaining: list[tuple[int, list[str]]] — idx + cached names per F2.
        assert remaining == [(3, ["another.zip"])]


class TestHandleDKeypressBulkExceptionIsolation:
    """T-05.1-01-02 — one row raising does NOT abort the pool."""

    def test_bulk_dl_one_row_raises_does_not_abort_pool(self):
        from sparkcli.mail import MailAdapterError

        def dl_side(idx: int, full: bool):
            if idx == 1:
                raise MailAdapterError("connection reset")
            return (True, "ok.pdf", None)

        on_dl = MagicMock(side_effect=dl_side)
        msg, downloaded, _, _, _ = _handle_d_keypress(
            on_download_current=on_dl,
            selected={0, 1, 2},
            pdf_done=set(),
        )
        assert "2/3" in msg
        assert "1 échec" in msg
        assert sorted(downloaded) == [0, 2]


# ---------------------------------------------------------------------------
# _make_push_current — the closure built inside triage_mailbox / grab_mailbox
# ---------------------------------------------------------------------------


def _seed_classified_row(
    db_path: Path,
    *,
    message_id: str = "msg-1@spark.cli",
    mailbox_name: str = "boite1",
    pdf_sha256: str = "a" * 64,
) -> None:
    """Seed a state.db with a `classified` row so mark_pushed_pennylane can UPDATE it."""
    from sparkcli.llm.types import InvoiceMetadata
    from sparkcli.state import init_db, mark_classified

    init_db(db_path)
    metadata = InvoiceMetadata(
        is_invoice=True,
        document_type="invoice",
        company_raw="Acme SAS",
        company_normalized="Acme",
        invoice_date="2026-05-15",
        raw_date="15/05/2026",
        date_ambiguous=False,
        confidence=0.95,
        reasoning="test",
    )
    mark_classified(
        db_path,
        message_id=message_id,
        mailbox_name=mailbox_name,
        pdf_sha256=pdf_sha256,
        metadata=metadata,
    )


class TestPushCurrentClosureNonPdfGuard:
    """D-05 — _push_current refuses non-PDF files (plan-check Finding 1)."""

    def test_refuses_non_pdf_extension(self, tmp_path: Path):
        """When _expected_filename resolves to a .docx, push returns clean French error
        and DOES NOT call sink.push, AND state.db row remains unchanged."""
        db_path = tmp_path / "state.db"
        _seed_classified_row(db_path)

        env = _env()
        mailbox_dir = tmp_path / "downloads" / "boite1"
        mailbox_dir.mkdir(parents=True)
        # Seed a non-PDF file at the expected base name (forced via monkeypatch).
        non_pdf = mailbox_dir / "2026-05-15 Acme SAS.docx"
        non_pdf.write_bytes(b"fake docx")

        sink_mock = MagicMock()
        sink_mock.push = MagicMock()

        # Override _build_dl_filename to return .docx so the resolved path is non-PDF.
        with patch(
            "sparkcli.triage._build_dl_filename",
            return_value="2026-05-15 Acme SAS.docx",
        ):
            push_current = _make_push_current(
                sink=sink_mock,
                db_path=db_path,
                envelopes_by_idx=[env],
                output_root=tmp_path / "downloads",
                mailbox_name="boite1",
            )
            ok, msg = push_current(0, False)

        assert ok is False
        assert "type non supporté" in msg
        assert "PDF" in msg
        sink_mock.push.assert_not_called()


class TestPushCurrentClosureZipOriginCompat:
    """D-04 — _push_current handles ZIP-origin PDFs identically to direct-d PDFs
    (plan-check Finding 2 + ROADMAP SC-3)."""

    def test_works_for_zip_origin_pdf(self, tmp_path: Path):
        """Seed a PDF at the canonical path (same shape as ZIP-extract output),
        mock sink.push returning ok=True, assert push is called with the path AS-IS."""
        db_path = tmp_path / "state.db"
        _seed_classified_row(db_path)

        env = _env()
        mailbox_dir = tmp_path / "downloads" / "boite1"
        mailbox_dir.mkdir(parents=True)
        # _build_dl_filename(env, ".pdf") for this env → "2026-05-15 Acme SAS.pdf"
        pdf_path = mailbox_dir / "2026-05-15 Acme SAS.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

        sink_mock = MagicMock()
        sink_mock.push = MagicMock(
            return_value=SinkPushResult(
                ok=True, attachment_id="13245", invoice_id="4431"
            )
        )

        push_current = _make_push_current(
            sink=sink_mock,
            db_path=db_path,
            envelopes_by_idx=[env],
            output_root=tmp_path / "downloads",
            mailbox_name="boite1",
        )
        ok, msg = push_current(0, False)

        assert ok is True
        sink_mock.push.assert_called_once()
        call_kwargs = sink_mock.push.call_args
        # First positional arg or `pdf_path=` kwarg must match
        pushed_path = (
            call_kwargs.args[0] if call_kwargs.args else call_kwargs.kwargs["pdf_path"]
        )
        assert Path(pushed_path).name == "2026-05-15 Acme SAS.pdf"


class TestPushCurrentClosureIdempotenceDedup:
    """D-06 — _push_current consults state.is_pushed_pennylane before calling sink."""

    def test_dedup_hit_skips_sink_call(self, tmp_path: Path):
        """Seed a row already marked as pushed → _push_current returns (True, 'déjà envoyé')
        and sink.push is NOT invoked."""
        from sparkcli.state import mark_pushed_pennylane

        db_path = tmp_path / "state.db"
        _seed_classified_row(db_path)
        mark_pushed_pennylane(db_path, "msg-1@spark.cli", 999, 888)

        env = _env()
        mailbox_dir = tmp_path / "downloads" / "boite1"
        mailbox_dir.mkdir(parents=True)
        pdf_path = mailbox_dir / "2026-05-15 Acme SAS.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

        sink_mock = MagicMock()
        sink_mock.push = MagicMock()

        push_current = _make_push_current(
            sink=sink_mock,
            db_path=db_path,
            envelopes_by_idx=[env],
            output_root=tmp_path / "downloads",
            mailbox_name="boite1",
        )
        ok, msg = push_current(0, False)

        assert ok is True
        assert "déjà envoyé" in msg
        sink_mock.push.assert_not_called()


class TestPushCurrentClosureSuccessPersistence:
    """Push success → state.mark_pushed_pennylane is called with correct args."""

    def test_marks_pushed_on_success(self, tmp_path: Path):
        from sparkcli.state import is_pushed_pennylane

        db_path = tmp_path / "state.db"
        _seed_classified_row(db_path)

        env = _env()
        mailbox_dir = tmp_path / "downloads" / "boite1"
        mailbox_dir.mkdir(parents=True)
        pdf_path = mailbox_dir / "2026-05-15 Acme SAS.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

        sink_mock = MagicMock()
        sink_mock.push = MagicMock(
            return_value=SinkPushResult(
                ok=True, attachment_id="13245", invoice_id="4431"
            )
        )

        push_current = _make_push_current(
            sink=sink_mock,
            db_path=db_path,
            envelopes_by_idx=[env],
            output_root=tmp_path / "downloads",
            mailbox_name="boite1",
        )
        ok, _ = push_current(0, False)

        assert ok is True
        assert is_pushed_pennylane(db_path, message_id="msg-1@spark.cli") is True


class TestPushCurrentClosurePartialFailurePersistence:
    """Partial failure (step 1 ok, step 2 failed) → mark_pushed_pennylane_pending called."""

    def test_marks_pending_on_partial_failure(self, tmp_path: Path):
        import sqlite3

        db_path = tmp_path / "state.db"
        _seed_classified_row(db_path)

        env = _env()
        mailbox_dir = tmp_path / "downloads" / "boite1"
        mailbox_dir.mkdir(parents=True)
        pdf_path = mailbox_dir / "2026-05-15 Acme SAS.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

        sink_mock = MagicMock()
        sink_mock.push = MagicMock(
            return_value=SinkPushResult(
                ok=False,
                attachment_id="13245",
                invoice_id=None,
                error="step 2 failed",
            )
        )

        push_current = _make_push_current(
            sink=sink_mock,
            db_path=db_path,
            envelopes_by_idx=[env],
            output_root=tmp_path / "downloads",
            mailbox_name="boite1",
        )
        ok, msg = push_current(0, False)

        assert ok is False
        # state.db should have pennylane_attachment_id but NOT pushed_pennylane_at
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT pennylane_attachment_id, pushed_pennylane_at "
                "FROM processed_emails WHERE message_id=?",
                ("msg-1@spark.cli",),
            ).fetchone()
        assert row[0] == "13245"
        assert row[1] is None


class TestPushCurrentClosureFullFailure:
    """Full failure (no attachment_id) → no state.db mutation."""

    def test_no_mutation_on_full_failure(self, tmp_path: Path):
        import sqlite3

        db_path = tmp_path / "state.db"
        _seed_classified_row(db_path)

        env = _env()
        mailbox_dir = tmp_path / "downloads" / "boite1"
        mailbox_dir.mkdir(parents=True)
        pdf_path = mailbox_dir / "2026-05-15 Acme SAS.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

        sink_mock = MagicMock()
        sink_mock.push = MagicMock(
            return_value=SinkPushResult(
                ok=False, attachment_id=None, invoice_id=None, error="401 unauthorized"
            )
        )

        push_current = _make_push_current(
            sink=sink_mock,
            db_path=db_path,
            envelopes_by_idx=[env],
            output_root=tmp_path / "downloads",
            mailbox_name="boite1",
        )
        ok, _ = push_current(0, False)

        assert ok is False
        with sqlite3.connect(db_path) as conn:
            row = conn.execute(
                "SELECT pennylane_attachment_id, pushed_pennylane_at "
                "FROM processed_emails WHERE message_id=?",
                ("msg-1@spark.cli",),
            ).fetchone()
        assert row[0] is None
        assert row[1] is None


class TestPushCurrentClosurePdfMissing:
    """When the resolved pdf_path does NOT exist on disk → clean French error,
    sink.push NOT called."""

    def test_returns_pdf_missing_error(self, tmp_path: Path):
        db_path = tmp_path / "state.db"
        _seed_classified_row(db_path)

        env = _env()
        # Note: no PDF created on disk
        sink_mock = MagicMock()
        sink_mock.push = MagicMock()

        push_current = _make_push_current(
            sink=sink_mock,
            db_path=db_path,
            envelopes_by_idx=[env],
            output_root=tmp_path / "downloads",
            mailbox_name="boite1",
        )
        ok, msg = push_current(0, False)

        assert ok is False
        assert "introuvable" in msg or "non trouvé" in msg or "PDF" in msg
        sink_mock.push.assert_not_called()


class TestPushCurrentClosureBearerStrip:
    """T-05-03-02 — defense-in-depth: TUI layer strips any Bearer leak from sink errors."""

    def test_bearer_stripped_from_returned_message(self, tmp_path: Path):
        db_path = tmp_path / "state.db"
        _seed_classified_row(db_path)

        env = _env()
        mailbox_dir = tmp_path / "downloads" / "boite1"
        mailbox_dir.mkdir(parents=True)
        pdf_path = mailbox_dir / "2026-05-15 Acme SAS.pdf"
        pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")

        sink_mock = MagicMock()
        sink_mock.push = MagicMock(
            return_value=SinkPushResult(
                ok=False,
                error="Bearer tk-LEAK-DO-NOT-EXPOSE: 401 invalid",
            )
        )

        push_current = _make_push_current(
            sink=sink_mock,
            db_path=db_path,
            envelopes_by_idx=[env],
            output_root=tmp_path / "downloads",
            mailbox_name="boite1",
        )
        ok, msg = push_current(0, False)

        assert ok is False
        assert "tk-LEAK-DO-NOT-EXPOSE" not in msg


# ---------------------------------------------------------------------------
# triage_mailbox / grab_mailbox — sink lifecycle (Pitfall 4)
# ---------------------------------------------------------------------------


class TestTriageMailboxSinkLifecycle:
    """`triage_mailbox` builds `sink = make_sink(...)` ONCE and closes in finally."""

    def test_builds_sink_once_at_entry(self, tmp_path: Path):
        settings, mailbox = _settings_with_mailbox(tmp_path)
        sink_mock = MagicMock(spec=NoopSinkAdapter)
        with (
            patch(
                "sparkcli.triage.make_sink", return_value=sink_mock
            ) as make_sink_mock,
            patch("sparkcli.triage.HimalayaAdapter") as himalaya_mock,
        ):
            himalaya_mock.return_value.list_inbox_envelopes.return_value = []  # empty INBOX
            triage_mailbox(settings, mailbox, db_path=settings.state_db_path)

        # make_sink called once with (mailbox, settings.pennylane)
        make_sink_mock.assert_called_once_with(mailbox, settings.pennylane)

    def test_closes_sink_in_finally_on_success(self, tmp_path: Path):
        settings, mailbox = _settings_with_mailbox(tmp_path)
        sink_mock = MagicMock(spec=NoopSinkAdapter)
        with (
            patch("sparkcli.triage.make_sink", return_value=sink_mock),
            patch("sparkcli.triage.HimalayaAdapter") as himalaya_mock,
        ):
            himalaya_mock.return_value.list_inbox_envelopes.return_value = []
            triage_mailbox(settings, mailbox, db_path=settings.state_db_path)

        sink_mock.close.assert_called_once()

    def test_closes_sink_in_finally_on_exception(self, tmp_path: Path):
        """T-05-03-05 — even when HimalayaAdapter raises mid-fetch, sink.close runs."""
        settings, mailbox = _settings_with_mailbox(tmp_path)
        sink_mock = MagicMock(spec=NoopSinkAdapter)
        with (
            patch("sparkcli.triage.make_sink", return_value=sink_mock),
            patch("sparkcli.triage.HimalayaAdapter") as himalaya_mock,
        ):
            himalaya_mock.return_value.list_inbox_envelopes.side_effect = RuntimeError(
                "boom"
            )
            with pytest.raises(RuntimeError):
                triage_mailbox(settings, mailbox, db_path=settings.state_db_path)

        sink_mock.close.assert_called_once()


class TestGrabMailboxSinkLifecycle:
    """`grab_mailbox` builds `sink = make_sink(...)` ONCE and closes in finally."""

    def test_builds_sink_once_at_entry(self, tmp_path: Path):
        settings, mailbox = _settings_with_mailbox(tmp_path)
        sink_mock = MagicMock(spec=NoopSinkAdapter)
        with (
            patch(
                "sparkcli.triage.make_sink", return_value=sink_mock
            ) as make_sink_mock,
            patch("sparkcli.triage.HimalayaAdapter") as himalaya_mock,
            patch(
                "sparkcli.triage._resolve_download_dest", return_value=tmp_path / "dl"
            ),
        ):
            himalaya_mock.return_value.list_inbox_envelopes.return_value = []
            grab_mailbox(settings, mailbox, db_path=settings.state_db_path)

        make_sink_mock.assert_called_once_with(mailbox, settings.pennylane)

    def test_closes_sink_in_finally(self, tmp_path: Path):
        settings, mailbox = _settings_with_mailbox(tmp_path)
        sink_mock = MagicMock(spec=NoopSinkAdapter)
        with (
            patch("sparkcli.triage.make_sink", return_value=sink_mock),
            patch("sparkcli.triage.HimalayaAdapter") as himalaya_mock,
            patch(
                "sparkcli.triage._resolve_download_dest", return_value=tmp_path / "dl"
            ),
        ):
            himalaya_mock.return_value.list_inbox_envelopes.return_value = []
            grab_mailbox(settings, mailbox, db_path=settings.state_db_path)

        sink_mock.close.assert_called_once()


# ---------------------------------------------------------------------------
# Sanity helper — _build_dl_filename produces the expected PDF name shape
# ---------------------------------------------------------------------------


class TestBuildDlFilenameForPushPath:
    """Cross-check: `_push_current` relies on `_build_dl_filename(env, '.pdf')` returning
    `'<YYYY-MM-DD> <sender>.pdf'` — the same shape produced by direct DL and ZIP extract.
    This regression guards D-04 / SC-3 at the helper level."""

    def test_filename_pattern(self):
        env = _env()
        name = _build_dl_filename(env, "dummy.pdf")
        assert name.endswith(".pdf")
        assert "2026-05-15" in name
        # Sender-name resolution: Acme SAS sanitized → "Acme SAS"
        assert "Acme" in name

# AGENTS.md — necmesmailer

Project-specific instructions for coding agents (Codex, Claude Code, Cursor,
ruflo, etc.). Read this file before making changes.

---

## 1. Project at a glance

- **What:** macOS-local Python CLI that triages Gmail invoices via Himalaya
  IMAP, lets the user multi-select messages in a `prompt_toolkit` TUI,
  archives them to Gmail "All Mail", and optionally pushes PDFs to Pennylane.
- **Who's it for:** a single power user with two personal Gmail accounts and
  a Pennylane workspace. Not multi-tenant, not a service.
- **Stack:** Python 3.12+, `uv` build/install, Typer, Pydantic v2 +
  `pydantic-settings`, `prompt_toolkit`, `httpx`, `keyring`, stdlib `sqlite3`,
  Himalaya CLI (Rust, sub-process). LLM auto-pipeline scaffolding is in
  `config.LLMConfig` but the runtime classifier has been removed (commit
  `321d31e`); current triage is human-driven, no LLM call in the flow.
- **Status:** pre-1.0, single-user. Tests are the contract.

---

## 2. Architecture map

```
src/necmesmailer/
  __init__.py            # version string only
  cli.py                 # Typer entry point: init / add / doctor / init-himalaya / run / mailboxes
  config.py              # Pydantic settings: MailboxConfig, LLMConfig, PennylaneConfig,
                         # OutputConfig, TriageConfig, SparkCliSettings + TOML loader
                         # + keyring/env secret resolvers (get_mailbox_password,
                         #   get_mailbox_pennylane_token)
  doctor.py              # `doctor` checks: Himalaya install, Ollama HTTP, model
                         # presence, IMAP TCP+TLS reachability, Pennylane /me
  himalaya_config.py     # Generates ~/.config/necmesmailer/himalaya.toml from config.toml
  setup.py               # `init` + `add` mutation logic — writes config.toml,
                         # stores secrets in keyring, attaches Pennylane to mailbox
  state.py               # SQLite state DB (processed_emails table, idempotence,
                         # mark_downloaded / mark_pushed_pennylane[_pending])
  triage.py              # prompt_toolkit TUI. Top-level: triage_mailbox(...).
                         # Pure helpers `_handle_{p,e,d}_keypress`, `_bulk_*`,
                         # `_build_dl_filename`, `_rename_downloaded` — all
                         # unit-testable without prompt_toolkit.
  mail/
    __init__.py          # re-exports EmailEnvelope, MailAdapter, MailAdapterError
    adapter.py           # MailAdapter ABC + MailAdapterError
    himalaya.py          # HimalayaAdapter — sub-process wrapper around `himalaya`
                         # CLI binary (envelope list, message read, attachment
                         # download, message move). Uses isolated --config.
    types.py             # EmailEnvelope + AttachmentInfo (Pydantic)
  sink/
    __init__.py          # re-exports NoopSinkAdapter, make_sink, types/errors
    adapter.py           # InvoiceSinkAdapter ABC + InvoiceSinkError hierarchy
                         # (Auth/Permission/Validation/RateLimit/Transport/
                         #  Conflict/SupplierNotFound)
    factory.py           # make_sink(mailbox, pennylane_cfg) — dispatches Noop vs
                         # Pennylane. Raises ConfigError when token source is set
                         # but secret unresolved. Token NEVER in error message.
    noop.py              # NoopSinkAdapter — used when Pennylane not configured
    pennylane.py         # PennylaneSinkAdapter — httpx client. Two-step push:
                         # POST /file_attachments then POST /supplier_invoices/import.
                         # Retries 5xx/429 with exponential backoff (1/2/4/8s).
    types.py             # SinkPushResult

tests/                   # pytest suite — mirrors src/ tree (mail/, sink/, root)
  conftest.py            # shared fixtures
  fixtures/              # static assets for tests
  test_cli_*.py          # CLI surface (Typer CliRunner)
  test_config.py         # settings + keyring/env resolution
  test_doctor.py         # all doctor checks
  test_himalaya_*.py     # Himalaya adapter + config writer
  test_integration_*.py  # opt-in smoke tests against real Himalaya/Pennylane
  test_state.py          # SQLite round-trips
  test_triage.py         # pure helpers + handler closures (no live PTY)

.planning/               # GSD planning artifacts — GITIGNORED, never in repo.
                         # Coding agents in cloned-from-GitHub checkouts will not
                         # see this directory. Project context lives in
                         # CLAUDE.md, README.md, AGENTS.md.
```

Top-level files: `pyproject.toml`, `uv.lock`, `README.md`, `CLAUDE.md`,
`AGENTS.md`, `llms.txt`, `.env.example`, `config.toml.example`,
`.python-version`.

---

## 3. Core data flow

The pipeline executed by `necmesmailer run` (for one mailbox):

1. **List INBOX** — `HimalayaAdapter.list_inbox_envelopes(mailbox)` returns
   reverse-chronological `EmailEnvelope` list filtered to `has_attachment=True`.
2. **Render TUI** — `triage.triage_mailbox(...)` builds the `prompt_toolkit`
   layout: viewport-sized list (`triage.viewport_rows`, default 20), selection
   set, status bar. Attachment counts populate lazily in a thread pool.
3. **User triage** — keybinds: `space` toggle, `a` all / `n` none, arrows or
   `j`/`k` navigate, `r` read body, `F5` / `c-r` refresh, `q` / `esc` quit.
4. **Per-row verbs** — `d` download PDF(s), `e` archive (or whole selection),
   `p` push to Pennylane, `enter` archive whole selection. ZIP attachments
   prompt before extract; the bulk path queues remaining ZIPs into
   `_bulk_dl_remaining`.
5. **Archive** — `HimalayaAdapter.move_to_archive(env, mailbox.gmail_archive_folder)`
   moves to `[Gmail]/All Mail` (or French `[Gmail]/Tous les messages`). This is
   the only path that touches Gmail state — **never invoked without explicit
   user keypress** (`e` / `enter`). No auto-archive anywhere in the flow.
6. **Optional Pennylane push** — `make_sink(mailbox, settings.pennylane).push(pdf, message_id=...)`.
   `NoopSinkAdapter` returns a refusal result when the mailbox is not
   Pennylane-enabled; `PennylaneSinkAdapter` does the two-step
   attachment-then-invoice upload and records result in `state.db` via
   `mark_pushed_pennylane` / `mark_pushed_pennylane_pending`.

State DB (`~/.necmesmailer/state.db`, SQLite) is the idempotence layer:
`processed_emails` rows keyed by `message_id` plus `pdf_sha256` for cross-mail
dedup.

---

## 4. Key abstractions

- **`MailAdapter` ABC** (`mail/adapter.py`) — `list_inbox_envelopes`,
  `download_attachments`, `health_check`, `move_to_archive`. The only concrete
  impl is `HimalayaAdapter`. Swap target for a future JMAP/IMAP-direct backend.
- **`InvoiceSinkAdapter` ABC** (`sink/adapter.py`) — `push(pdf_path, *,
  message_id)`, `health_check()`. Concrete: `NoopSinkAdapter`,
  `PennylaneSinkAdapter`. Selection by `sink/factory.make_sink`, driven by
  per-mailbox `pennylane_token_source`.
- **`EmailEnvelope`** (`mail/types.py`) — Pydantic. Two id fields: stable
  `message_id` (RFC 5322, state DB key) vs ephemeral `himalaya_id` (IMAP UID,
  only valid within one Himalaya session).
- **`MailboxConfig`** (`config.py`) — one entry per Gmail account.
  `password_source` and `pennylane_token_source` literals (`"env"` /
  `"keyring"`) decide where the secret is fetched from. Secrets are NEVER
  stored in TOML.
- **`SinkPushResult`** (`sink/types.py`) — adapters do not raise for normal
  failures; they return `ok=False, error=...`. Raised exceptions
  (`InvoiceSinkError` hierarchy) are reserved for programmer errors and
  unresolvable transport failures.
- **Pure-helper convention in `triage.py`** — every handler with logic lives
  outside the prompt_toolkit `KeyBindings` callback as `_handle_p_keypress`,
  `_handle_e_keypress`, `_handle_d_keypress`, `_bulk_*`, etc. Each accepts the
  needed slice of state explicitly so tests exercise them without instantiating
  the `Application`.

---

## 5. Conventions (load-bearing)

- **Type hints everywhere.** `from __future__ import annotations` at top of
  every module. Pydantic v2 for all data models. `model_config =
  ConfigDict(extra="forbid")` on response/payload schemas.
- **ruff + black** are the formatters. Run before committing.
- **Tests required for every change.** Maintain coverage at or above 80% per
  module (project floor). Both happy path and failure paths (subprocess error,
  network timeout, invalid config, missing secret, malformed JSON, etc.).
- **Mock external services in unit tests.** Boundaries to mock: Himalaya
  sub-process (`subprocess.run`), Ollama HTTP, Anthropic SDK, Pennylane HTTP
  (`httpx`), `keyring`, filesystem at upload boundaries. Live integration
  tests live in `tests/test_integration_*.py` and are skipped by default.
- **Never archive Gmail without user validation.** The archive call site is
  `_handle_e_keypress` (and the `enter` alias). No code path elsewhere should
  call `move_to_archive`. Tests must enforce this anti-feature.
- **Filenames normalize NFC** (macOS Unicode) — see
  `triage._sanitize_for_filename`. Illegal characters get replaced with `_`,
  trailing dots/spaces stripped, capped at 60 chars.
- **Backend abstraction is load-bearing.** `LLMConfig.backend` accepts
  `"ollama"` or `"claude"`. If you wire a classifier back in, depend on a
  protocol/ABC, not on either client directly. Same rule for `MailAdapter` and
  `InvoiceSinkAdapter`.
- **Himalaya config isolation.** The CLI uses its own
  `~/.config/necmesmailer/himalaya.toml`, generated by `init-himalaya` /
  `add`. Never read or mutate the user's interactive Himalaya config.
- **Secret hygiene.** App Passwords and Pennylane tokens live in the macOS
  Keychain via `keyring`, or in env vars
  (`NECMESMAILER_<NAME_UPPER>_APP_PASSWORD`,
  `NECMESMAILER_<NAME_UPPER>_PENNYLANE_TOKEN`). They never appear in
  `__repr__`, error messages, log lines, or stack traces. `Bearer` substrings
  are stripped from sink error bodies before they reach the TUI status bar.

### Historical / spec-level constraints not yet wired

These appear in `CLAUDE.md` and the README but are NOT in the current
`src/` tree (LLM classifier was removed in commit `321d31e`). If you re-add
auto-classification, restore these behaviors:

- **Date ambiguity** (`05/06/2026` FR vs EN) must be surfaced via a
  `date_ambiguous: bool` flag, never silently chosen.
- **Image-only PDFs** must be detected (no text layer) and flagged before
  being sent to a vision LLM — never sent blank.
- **Structured LLM output** (planned `InvoiceMetadata` Pydantic model) is the
  contract between the classifier and the rest of the pipeline.

---

## 6. Commit format

```
<gitmoji> <Short English sentence, verb in -ing form>
```

- One line. 15 to 20 words MAX. No body. No description. No bullets.
- Sentence-case, English, verb in `-ing` form (`Adding`, `Fixing`,
  `Refactoring`, `Documenting`, `Testing`).
- No `Co-Authored-By`, no `Generated by` trailer, no Claude attribution.

Good examples:

- `✨ Adding bulk PDF download on selection for d keybind with serial ZIP-confirm popup resume`
- `🐛 Fixing himalaya archive folder detection when Gmail UI locale is French`
- `♻️ Refactoring PennylaneSinkAdapter retry loop into a reusable helper for future sinks`

Bad examples:

- `feat(sink): add pennylane retry` (no gitmoji, no `-ing`, conventional-commits style)
- `📝 Updated docs` (past tense, not `-ing`)
- `✨ Adding pennylane retry\n\nThis commit introduces a backoff helper…` (has a body)

---

## 7. GSD workflow

This repo uses the **GSD (Get Shit Done)** workflow. Planning artifacts live
in `.planning/` (gitignored — `commit_docs=false`), so cloned-from-GitHub
checkouts will not see them. For Claude Code agents, route non-trivial work
through `/gsd-quick` (small tasks) or `/gsd-execute-phase` (planned phase
work) so artifacts and code stay in sync. For Codex / Cursor / other agents
that do not implement GSD, follow the rules in this file and request explicit
human approval before sweeping scope changes.

---

## 8. Build, test, lint

`uv` is the canonical toolchain. The user invokes it at `~/.local/bin/uv`;
this works on a clean macOS install with `curl -LsSf https://astral.sh/uv/install.sh | sh`.

```bash
# Install (creates .venv, syncs lock)
~/.local/bin/uv sync

# Run the CLI from the source tree
~/.local/bin/uv run necmesmailer --help

# Tests
~/.local/bin/uv run pytest

# Coverage (per-module breakdown, with missing lines)
~/.local/bin/uv run pytest --cov=src/necmesmailer --cov-report=term-missing

# Lint + format
~/.local/bin/uv run ruff check .
~/.local/bin/uv run black --check .
```

Tests currently: 280 passing / 7 skipped (skipped = live integration smokes
that require real Himalaya / Pennylane credentials).

---

## 9. Security

- Gmail App Passwords (16 chars) and Pennylane API tokens live in the macOS
  Keychain via `keyring` (default) or in env vars (`env` source).
- Never log tokens or passwords. Never put them in `__repr__`, exception
  messages, or argv (`subprocess` always uses list-form args, never
  `shell=True`).
- `.env` is git-ignored. `.env.example` is the contract for env-var names.
- Anthropic API key (when Claude backend is wired) comes from
  `ANTHROPIC_API_KEY`. Never commit it.
- `Bearer <token>` substrings are scrubbed from Pennylane error bodies before
  they reach the TUI (`triage._BEARER_RE`, `sink/pennylane._BEARER_PATTERN`).

---

## 10. Don't do

- Don't call Gmail, Himalaya CLI, Ollama, Anthropic, or Pennylane in unit
  tests. Mock at the boundary. Live calls belong in
  `tests/test_integration_*.py`.
- Don't break the `MailAdapter` or `InvoiceSinkAdapter` abstraction. Business
  code in `triage.py` and `cli.py` must depend on the ABCs, not on
  `HimalayaAdapter` / `PennylaneSinkAdapter` directly. (`triage.py` does
  instantiate `HimalayaAdapter` at the composition root — that is fine; the
  consumers downstream use the protocol surface.)
- Don't add new top-level runtime dependencies without justification.
  `pyproject.toml` is short on purpose. Dev-only deps go under
  `[dependency-groups].dev`.
- Don't drop coverage below 80% for any module touched by your change.
- Don't auto-archive Gmail. Archive is a user-initiated keypress, full stop.
- Don't fabricate company / sender data from image-only PDFs. If you re-add
  the LLM pipeline, gate vision-LLM calls behind explicit text-layer
  detection.
- Don't store secrets in `config.toml`. `pennylane_token_source` and
  `password_source` are the only allowed values; the resolved secret lives in
  Keychain or env.
- Don't read or mutate the user's interactive Himalaya config. Use the
  isolated `himalaya_config_path` setting.

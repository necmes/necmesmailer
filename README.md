# necmesmailer

> Triage Gmail invoices with a local LLM and push them to Pennylane — all from your terminal.

[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-TBD-lightgrey.svg)](#license)
[![Tests](https://img.shields.io/badge/tests-pending%20CI-yellow.svg)](#development)
[![Coverage](https://img.shields.io/badge/coverage-%E2%89%A580%25-brightgreen.svg)](#development)

`necmesmailer` is a macOS-first Python CLI that turns invoice triage into a single,
keyboard-driven loop. It lists unread mail across one or more Gmail mailboxes via
[Himalaya](https://pimalaya.org/himalaya/), classifies PDF attachments with a local
LLM (Ollama by default, switchable to the Anthropic Claude API), and lets you sweep
the results in an interactive TUI. Nothing leaves your inbox until you press the
key — the tool proposes, you decide, and only validated rows get archived in Gmail
or pushed to Pennylane.

---

## Why

Invoice handling across multiple personal Gmail accounts means the same chore over
and over: open the message, download the PDF, rename it, file it in the right
folder, archive the email, optionally upload it to accounting. `necmesmailer`
batches that loop. A local LLM names the file `YYYY-MM-DD COMPANY.pdf`, the TUI
shows the queue, and a single keypress per row does the archive plus the
Pennylane push — with a human gate every time, so misclassifications never reach
your inbox.

---

## Features

- **Multi-mailbox Gmail** via the Himalaya CLI (IMAP, Gmail App Password — no OAuth).
- **Local PDF classification** with Ollama (`qwen2.5vl:7b` vision model by default)
  or switch to the Anthropic Claude API with one config line.
- **Interactive TUI** with multi-row selection, bulk archive (`e`), bulk download
  (`d`), Pennylane push (`p`), and an in-place email reader (`r`).
- **Auto-rename and file** to `~/Downloads/<MailboxName>/YYYY/YYYY-MM-DD COMPANY.pdf`
  with NFC Unicode normalisation for accents in company names.
- **Spark Mail-compatible archive** — moves the email to `[Gmail]/All Mail`
  (or `[Gmail]/Tous les messages` on French Gmail), so it shows up as "done"
  on the next IMAP sync in Spark.
- **Pennylane integration** per mailbox: opt-in token storage, sandbox-aware
  `doctor` probe, idempotent invoice upload with retry/backoff.
- **Secrets in macOS Keychain** via `keyring` — App Passwords and Pennylane
  tokens never touch your repo or shell history.

---

## Requirements

- **macOS** (primary target — uses Keychain via `keyring`; Apple Silicon recommended
  for Ollama Metal acceleration).
- **Python 3.12+**
- **[Himalaya CLI](https://pimalaya.org/himalaya/)** — `brew install himalaya`
- **[Ollama](https://ollama.com/)** with the `qwen2.5vl:7b` model pulled —
  *or* an Anthropic API key if you prefer the Claude backend.
- **Gmail App Password** per Google account (2FA must be enabled on the account
  before Google will let you generate one).
- **Optional: Pennylane API token** per mailbox if you want invoice push.

---

## Install

```bash
git clone https://github.com/necmes/necmesmailer.git
cd necmesmailer
uv sync
uv tool install .
```

If `~/.local/bin` is not on your `$PATH`, run `uv tool update-shell` and open a
new terminal. Verify with:

```bash
necmesmailer --version
# necmesmailer 0.1.0
```

You will also need the system-level prerequisites once:

```bash
brew install himalaya ollama
brew services start ollama
ollama pull qwen2.5vl:7b
```

---

## First-time setup

### 1. Generate a Gmail App Password

1. Open [https://myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords)
   while signed in to the Gmail account you want to use.
2. Make sure 2-step verification is enabled (Google will refuse otherwise).
3. Name the app `necmesmailer` and click **Create**.
4. Copy the 16-character password — Google only shows it once. Spaces are
   cosmetic; `necmesmailer` strips them.

Each App Password grants full IMAP access to one mailbox. Treat it like a session
credential. You can revoke it any time from the same page.

### 2. Initialise config and state

```bash
necmesmailer init
```

This creates:

- `~/.config/necmesmailer/config.toml` — the main config (LLM, output paths, etc.).
- `~/.necmesmailer/state.db` — local SQLite state (idempotence, processed emails).

### 3. Register a Gmail mailbox

```bash
necmesmailer add
```

Interactive prompts:

| Prompt | Notes |
| --- | --- |
| **Mailbox name** | lowercase, matches `^[a-z0-9_-]+$` (e.g. `boite1`, `pro`, `factures`). |
| **Gmail address** | the full address (`alice@gmail.com`). |
| **App Password** | the 16-char password from step 1 (hidden input). |
| **Storage** | `keyring` (macOS Keychain, recommended) or `env` (`.env` file). |
| **Add Pennylane?** | optional — paste a Pennylane API token + pick storage (`env` or `keyring`). |

Effects:

- Stores the App Password in the macOS Keychain (service `necmesmailer`).
- Appends a `[[mailboxes]]` block in `config.toml`.
- Regenerates `himalaya.toml` for you.
- Auto-detects the Gmail archive folder for your locale (`[Gmail]/All Mail`
  vs `[Gmail]/Tous les messages`).

Repeat for each Gmail account you want to triage. To attach Pennylane later
on an existing mailbox: `necmesmailer add --name <existing-name>`.

### 4. Verify with `doctor`

```bash
necmesmailer doctor
```

Runs the full pre-flight:

1. Himalaya binary on `PATH` and reports a version.
2. `himalaya.toml` parses and lists accounts.
3. Ollama HTTP endpoint is reachable.
4. Ollama text model (`qwen2.5:7b` by default) is pulled.
5. Ollama vision model (`qwen2.5vl:7b`) is pulled.
6. IMAP TCP+TLS reachable for each configured mailbox.
7. Pennylane API reachable + token valid (only for mailboxes opted in).

Exit code is `0` when nothing fails, `1` otherwise.

---

## Daily usage

```bash
necmesmailer run                    # picks the only mailbox, or prompts you to choose
necmesmailer run --mailbox boite1   # skip the picker
```

The TUI lists inbox emails. Move the cursor, select rows, then act. Selection
is the multiplier — every action below works on the cursor row by default and
on the whole selection when at least one row is ticked.

| Key | Action |
| --- | --- |
| `j` / `down`, `k` / `up` | Move cursor one row. |
| `pagedown` / `pageup` | Move cursor one viewport. |
| `g` / `home`, `G` / `end` | Jump to first / last row. |
| `space` | Toggle selection on the current row. |
| `a` / `n` | Select all / clear selection. |
| `r` | Read the email body inline (scroll with `j`/`k`, exit with `enter`/`esc`/`q`). |
| `d` | Download PDF attachments. `d` again on the same row pulls the remaining non-PDFs. For ZIPs, a `y`/`n` popup asks before extracting. |
| `e` | Archive the current row to Gmail "All Mail" — or archive the whole selection. |
| `p` | Push the downloaded PDF(s) to Pennylane (single row or bulk on selection). |
| `enter` | Archive the current selection (legacy alias of `e` when a selection is active). |
| `F5` / `Ctrl-R` | Refresh inbox. |
| `q` / `esc` / `Ctrl-C` | Quit. |

Validated rows write the renamed PDF to
`~/Downloads/<MailboxName>/YYYY/YYYY-MM-DD COMPANY.pdf`, archive the email in
Gmail, and (if configured) push the PDF to Pennylane.

### Listing configured mailboxes

```bash
necmesmailer mailboxes
```

Shows every `[[mailboxes]]` block with its email, password source and archive
folder. Handy when you have several accounts and want to remember which
shortcut name maps to which Gmail address.

---

## Switching backend (Ollama -> Claude)

The local Ollama backend is the default — free, GPU-accelerated on Apple Silicon,
about 15-30 s per PDF. Claude is faster (about 1-2 s per PDF) and more accurate
on tricky invoices; it costs roughly $0.0008 per PDF on `claude-haiku-4-5`.

1. Get an API key from [console.anthropic.com](https://console.anthropic.com/settings/keys).
2. Add it to your env (do **not** put it in `config.toml`):

   ```bash
   echo 'ANTHROPIC_API_KEY=sk-ant-...' >> ~/.config/necmesmailer/.env
   chmod 600 ~/.config/necmesmailer/.env
   ```

3. Edit `~/.config/necmesmailer/config.toml`:

   ```toml
   [llm]
   backend = "claude"
   claude_model = "claude-haiku-4-5"
   ```

4. `necmesmailer doctor` to confirm.

Going back to Ollama is a one-line change: `backend = "ollama"`.

---

## Configuration

`necmesmailer` reads its TOML config from (in priority order):

1. `--config` / `-c` flag.
2. `NECMESMAILER_CONFIG_PATH` env var.
3. `~/.config/necmesmailer/config.toml` (default).

Other relevant paths:

| Path | Purpose |
| --- | --- |
| `~/.config/necmesmailer/config.toml` | Main TOML config (mailboxes, LLM, output, paths). |
| `~/.config/necmesmailer/himalaya.toml` | Auto-generated Himalaya config (regenerated by `init-himalaya` or `add`). |
| `~/.config/necmesmailer/.env` | Optional env file (Anthropic key, password env vars). |
| `~/.necmesmailer/state.db` | SQLite state (idempotence, processed-email tracking). |
| macOS Keychain — service `necmesmailer` | App Passwords (`mailbox:<name>:app-password`) and Pennylane tokens (`pennylane:<name>:api-token`). |

Output layout is configurable too:

```toml
[output]
root = "~/Downloads"
subdir_template = "{mailbox_name}/{year}"
```

---

## Security

- App Passwords and Pennylane tokens default to the macOS Keychain (encrypted,
  protected by your login). Nothing sensitive is written to `config.toml`.
- The optional `.env` is `chmod 600` and git-ignored.
- Passwords are never logged: `keyring` and `subprocess` invocations use
  argv lists only, never `shell=True`.
- Gmail archive is gated by your explicit keypress in the TUI — no silent
  archive, no auto-run, no daemon.
- Pennylane pushes are idempotent: re-pressing `p` on an already-pushed row
  surfaces "already pushed" instead of double-uploading.

If an App Password leaks, revoke it at
[https://myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords).
Your main Google password stays untouched.

---

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `command not found: necmesmailer` | `uv tool update-shell`, open a new terminal, or use the full path `~/.local/bin/necmesmailer`. |
| `Ollama not running` | `brew services start ollama`. |
| `Model qwen2.5vl:7b not found` | `ollama pull qwen2.5vl:7b`. |
| `Himalaya binary not found` | `brew install himalaya`. |
| Doctor reports IMAP TCP+TLS fail | Check internet + reachability: `nc -z imap.gmail.com 993`. |
| App Password rejected at IMAP | Confirm 2FA is on **and** the App Password was generated from the same Gmail account. |
| `necmesmailer add` rejects the name | The name is already used in `config.toml`. Pick another, or pass `--name <existing>` to attach Pennylane to it instead. |
| Triage feels sluggish (several minutes) | Local Ollama bottleneck — switch to the Claude backend. |
| File written but email not archived | Resilient by design: the file stays on disk, the next run retries the archive step. |

---

## Development

```bash
git clone https://github.com/necmes/necmesmailer.git
cd necmesmailer
uv sync --all-extras
uv run pytest
uv run ruff check src tests
uv run ruff format src tests
```

- **Tests:** pytest with `pytest-cov`; the project targets at least 80 % line
  coverage per module.
- **Linting / formatting:** Ruff (lint + format).
- **Project workflow:** the repo uses the GSD (Get Shit Done) workflow under
  `.planning/` for planning artifacts. The directory is git-ignored.
- **Claude Code users:** project-specific guidance lives in `CLAUDE.md`
  (workspace) and `~/.claude/CLAUDE.md` (global).

---

## License

No license file is currently committed. Until one is added, all rights are
reserved by default. Pick a license (MIT, Apache-2.0 or similar) before
publishing publicly.

---

## Acknowledgements

- [Himalaya](https://pimalaya.org/himalaya/) — the Rust IMAP/JMAP CLI that powers mail access.
- [Ollama](https://ollama.com/) — local LLM runtime with Metal acceleration on Apple Silicon.
- [Anthropic Claude](https://www.anthropic.com/) — optional cloud LLM backend.
- [Typer](https://typer.tiangolo.com/) — CLI framework.
- [prompt_toolkit](https://python-prompt-toolkit.readthedocs.io/) — the interactive TUI engine.
- [Pennylane](https://www.pennylane.com/) — accounting SaaS target for invoice push.

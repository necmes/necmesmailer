# sparkcli

> Auto-sort email invoices from Gmail into organised PDF files — Himalaya + LLM, human-in-the-loop.

## Table of Contents

- [What is sparkcli](#1-what-is-sparkcli)
- [Requirements](#2-requirements)
- [Quick install](#3-quick-install)
- [Detailed setup](#4-detailed-setup)
- [Usage](#5-usage)
- [Switching backend: Ollama to Claude](#6-switching-backend-ollama-to-claude)
- [Config reference](#7-config-reference)
- [Spark "done" semantics](#8-spark-done-semantics)
- [Troubleshooting](#9-troubleshooting)
- [Roadmap v2](#10-roadmap-v2)
- [Credits](#11-credits)

---

## 1. What is sparkcli

sparkcli is a macOS CLI tool that automatically sorts email invoices from two Gmail accounts.
It fetches emails with PDF attachments via [Himalaya](https://pimalaya.org/himalaya/) (open-source Rust email CLI),
sends each PDF to a local LLM (Ollama) or the Claude API for classification and metadata extraction,
then renames and files the invoices as `YYYY-MM-DD COMPANY.pdf` under `~/Downloads/<MailboxName>/YYYY/`.

After you confirm which detections look correct (human-in-the-loop validation), sparkcli archives
the validated emails in Gmail — which Spark Mail interprets as "done" at the next sync.
No Spark Pro plan, no Spark CLI, no OAuth: just IMAP via Himalaya and a Gmail App Password.

---

## 2. Requirements

- macOS (tested on macOS Sequoia+)
- Python 3.12+
- [uv](https://docs.astral.sh/uv/) — fast Python package manager
- [Himalaya](https://pimalaya.org/himalaya/) email CLI (`brew install himalaya`)
- [Ollama](https://ollama.ai) — optional, only if using the local LLM backend
- Two personal Gmail accounts (`@gmail.com`) with 2FA enabled (required to generate App Passwords)

> **Note:** Google Workspace accounts are **not** supported in v1. App Passwords are deprecated
> for Workspace accounts (since September 2024), but they still work for personal `@gmail.com` accounts.

---

## 3. Quick install

```bash
brew install himalaya
git clone https://github.com/necmes/sparkCli.git && cd sparkCli
uv tool install .
sparkcli init           # create config dir + starter config
sparkcli add            # register first mailbox (interactive)
sparkcli doctor         # verify prerequisites
sparkcli run --dry-run  # preview classification
```

If `sparkcli doctor` shows all checks passing, you are ready. Run `sparkcli run --dry-run` to verify
classification before writing anything permanent.

---

## 4. Detailed setup

### 4.1 Install Himalaya

```bash
brew install himalaya
himalaya --version   # should print: himalaya x.y.z
```

Himalaya is the open-source Rust email CLI that sparkcli uses to list inbox emails, download PDF
attachments, and archive validated emails via IMAP. sparkcli manages its own Himalaya config file
and invokes Himalaya as a sub-process — no conflict with any Himalaya configuration you may already have.

### 4.2 Generate a Gmail App Password

For each Gmail account you want sparkcli to access:

1. Ensure 2FA (2-Step Verification) is enabled on the Google account.
2. Visit: <https://myaccount.google.com/apppasswords>
3. Click "Create a new app-specific password", name it `sparkcli` (or anything).
4. Copy the 16-character password shown (it is shown **once only**, no spaces).
5. Store it using one of the two options described in Section 4.6 below.
6. Repeat for each Gmail account.

> App Passwords work for personal `@gmail.com` accounts. They are deprecated only for Google
> Workspace accounts — personal Gmail is not affected.

### 4.3 Install Ollama and pull the vision model (skip if using Claude backend)

```bash
brew install ollama         # or download the app from https://ollama.ai
ollama serve &              # start Ollama daemon in background
ollama pull qwen2.5vl:7b   # download the vision model (~5 GB)
```

Ensure `ollama serve` is running whenever you call `sparkcli run`. If you prefer to use the
Claude API instead, skip this step and see Section 6.

### 4.4 Install sparkcli

```bash
git clone https://github.com/necmes/sparkCli.git
cd sparkCli
uv tool install .
sparkcli --version   # should print: sparkcli 0.1.0
```

### 4.5 Set up config and register mailboxes

sparkcli includes setup helpers so you don't need to edit TOML or run Keychain commands by hand.

**Step 1 — Create the config directory and starter config:**

```bash
sparkcli init
```

This creates `~/.config/sparkcli/config.toml` with default LLM and output settings, and
`~/.sparkcli/` for the state database. Run it once. If the file already exists, use `--force`
to overwrite (warning: this loses existing mailbox entries).

**Step 2 — Register each Gmail mailbox:**

```bash
sparkcli add
```

This prompts you interactively for:
- **Mailbox name** — short logical name, e.g. `boite1` (lowercase, no spaces)
- **Gmail address** — your `@gmail.com` address
- **App Password** — your 16-character Gmail App Password (hidden input, spaces stripped)
- **Storage** — `keyring` (macOS Keychain, recommended) or `env` (`.env` file)
- **French locale** — `Y` if your Gmail interface is in French (sets archive folder to
  `[Gmail]/Tous les messages` instead of `[Gmail]/All Mail`)

After confirming, sparkcli stores the password securely, appends the mailbox to `config.toml`,
and regenerates `~/.config/sparkcli/himalaya.toml` automatically.

**Repeat `sparkcli add` for each Gmail account:**

```bash
sparkcli add   # second mailbox
```

**Full new-user flow:**

```bash
sparkcli init                    # creates config dir + starter config + state dir
sparkcli add                     # interactive: name, email, app password (hidden), keychain, French Y/N
sparkcli add                     # repeat for second mailbox
sparkcli doctor                  # verify all prerequisites
sparkcli run --dry-run           # preview classification without writing anything
sparkcli run                     # live pipeline with OK/KO validation prompt
```

> **Advanced / manual setup:** If you prefer to configure sparkcli by hand, copy
> `config.toml.example` to `~/.config/sparkcli/config.toml`, edit it directly, run
> `security add-generic-password` for each mailbox, then run
> `sparkcli init-himalaya --config ~/.config/sparkcli/config.toml` to generate the Himalaya config.
> See Section 7 (Config reference) for all available fields.

### 4.6 Run the pre-flight check

```bash
sparkcli doctor --config ~/.config/sparkcli/config.toml
```

All checks should show PASS:

| Check | What it verifies |
|-------|-----------------|
| Himalaya binary found | `himalaya` is on PATH and the version is compatible |
| Himalaya config found | The generated `himalaya.toml` exists |
| Ollama running | HTTP reachable at `http://localhost:11434` — skipped if `backend = "claude"` |
| Ollama model pulled | The configured model (`qwen2.5vl:7b`) is available — skipped if `backend = "claude"` |
| IMAP reachable (each mailbox) | TCP+TLS connection to `imap.gmail.com:993` succeeds |

If any check fails, see Section 9 (Troubleshooting).

---

## 5. Usage

### Pre-flight check

```bash
sparkcli doctor --config ~/.config/sparkcli/config.toml
```

### Dry run — fetch + classify, no files written, no emails archived

```bash
sparkcli run --dry-run --config ~/.config/sparkcli/config.toml
```

Displays a classification table (ID, mailbox, is_invoice, doc_type, company, invoice date,
ambiguity flag, confidence score). No files are written to disk; no emails are archived.

### Full pipeline

```bash
sparkcli run --config ~/.config/sparkcli/config.toml
```

Fetches inbox emails with PDF attachments, classifies each PDF with the configured LLM backend,
displays the validation table, then waits for your input before doing anything permanent.

### Single mailbox only

```bash
sparkcli run --mailbox boite1 --config ~/.config/sparkcli/config.toml
```

### Validation prompts

After the classification table is displayed, enter one of (syntax: `OK / KO 3 4 7 / KO all / cancel`):

| Input | Meaning |
|-------|---------|
| `OK` | Accept all detected invoices — file to disk and archive in Gmail |
| `KO 3 4 7` | Reject invoices with IDs 3, 4, and 7 — accept all others |
| `KO all` | Reject all — nothing written, nothing archived |
| `cancel` | Abort entirely — no files written, no emails archived (exit code 3) |

Only accepted invoices are filed to `~/Downloads/<mailbox>/<year>/YYYY-MM-DD COMPANY.pdf`
and archived in Gmail (move to `[Gmail]/All Mail`).

### Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Check failure or pipeline error |
| 2 | Config error or unknown mailbox |
| 3 | Cancelled by user (`cancel` at the validation prompt) |

### CLI help

```
 Usage: sparkcli [OPTIONS] COMMAND [ARGS]...

 Auto-classement factures email via Himalaya + LLM.

╭─ Options ────────────────────────────────────────────────────────────────────╮
│ --version                     Show version and exit.                         │
│ --install-completion          Install completion for the current shell.      │
│ --show-completion             Show completion for the current shell, to copy │
│                               it or customize the installation.              │
│ --help                        Show this message and exit.                    │
╰──────────────────────────────────────────────────────────────────────────────╯
╭─ Commands ───────────────────────────────────────────────────────────────────╮
│ doctor         Verify prerequisites: Himalaya, Ollama, IMAP reachability for │
│                each configured mailbox.                                      │
│ init-himalaya  Generate ~/.config/sparkcli/himalaya.toml from config.toml.   │
│ run            Fetch INBOX emails with PDF attachments, download to          │
│                /tmp/sparkcli, dedup, optionally record state.                │
╰──────────────────────────────────────────────────────────────────────────────╯
```

---

## 6. Switching backend: Ollama to Claude

No code change is needed. Edit `~/.config/sparkcli/config.toml`:

```toml
[llm]
backend = "claude"          # was "ollama"
claude_model = "claude-haiku-4-5"   # optional — this is the default
```

Then provide your Anthropic API key. Two options:

**Option A — `.env` file:**

```bash
echo "ANTHROPIC_API_KEY=sk-ant-..." >> .env
```

**Option B — macOS Keychain (recommended):**

```bash
security add-generic-password -s sparkcli-claude -a api-key -w "sk-ant-..."
```

Add to your shell profile (`~/.zshrc` or `~/.bash_profile`):

```bash
export ANTHROPIC_API_KEY=$(security find-generic-password -s sparkcli-claude -a api-key -w)
```

Get your API key at: <https://console.anthropic.com/settings/keys>

After switching, re-run doctor to confirm the new backend is healthy:

```bash
sparkcli doctor --config ~/.config/sparkcli/config.toml
```

To switch back to Ollama: set `backend = "ollama"` and ensure `ollama serve` is running.

---

## 7. Config reference

The default config path is `~/.config/sparkcli/config.toml`. This file is **not** git-tracked —
it lives outside the repo and contains your personal Gmail addresses (though never your passwords).

Below is the fully commented example showing every available field:

```toml
# config.toml.example — copy to ~/.config/sparkcli/config.toml and edit.
# NEVER store App Passwords or API keys here. Use macOS Keychain (preferred) or .env.

# ---- Mailboxes ----
# One [[mailboxes]] block per Gmail account.
# password_source = "keyring" → fetched via `keyring.get_password("sparkcli", "mailbox:<name>:app-password")`
# password_source = "env"     → fetched from env var SPARKCLI_<NAME>_APP_PASSWORD (uppercased)

[[mailboxes]]
name = "boite1"
email = "alice@gmail.com"
auth_type = "app-password"
password_source = "keyring"
imap_host = "imap.gmail.com"
imap_port = 993
# Archive folder: "[Gmail]/Tous les messages" for French Gmail accounts.
gmail_archive_folder = "[Gmail]/All Mail"

[[mailboxes]]
name = "boite2"
email = "bob@gmail.com"
auth_type = "app-password"
password_source = "env"
imap_host = "imap.gmail.com"
imap_port = 993
# Archive folder: "[Gmail]/Tous les messages" for French Gmail accounts.
gmail_archive_folder = "[Gmail]/All Mail"

# ---- LLM backend ----
[llm]
backend = "ollama"                       # "ollama" or "claude"
ollama_model = "qwen2.5vl:7b"
ollama_host = "http://localhost:11434"
claude_model = "claude-haiku-4-5"
# claude_api_key is read from env ANTHROPIC_API_KEY, never put it here.

# ---- Output layout ----
[output]
root = "~/Downloads"
subdir_template = "{mailbox_name}/{year}"

# ---- Paths ----
state_db_path = "~/.sparkcli/state.db"
himalaya_config_path = "~/.config/sparkcli/himalaya.toml"
```

**Field reference:**

| Field | Section | Default | Description |
|-------|---------|---------|-------------|
| `name` | `[[mailboxes]]` | required | Identifier used in output paths and env var names |
| `email` | `[[mailboxes]]` | required | Gmail address for this account |
| `auth_type` | `[[mailboxes]]` | `"app-password"` | Auth method — only `"app-password"` supported in v1 |
| `password_source` | `[[mailboxes]]` | `"env"` | Where to fetch the App Password: `"env"` or `"keyring"` |
| `imap_host` | `[[mailboxes]]` | `"imap.gmail.com"` | IMAP server hostname |
| `imap_port` | `[[mailboxes]]` | `993` | IMAP port (TLS) |
| `gmail_archive_folder` | `[[mailboxes]]` | `"[Gmail]/All Mail"` | IMAP folder for archiving — locale-dependent |
| `backend` | `[llm]` | `"ollama"` | LLM backend: `"ollama"` or `"claude"` |
| `ollama_model` | `[llm]` | `"qwen2.5vl:7b"` | Model name to use when `backend = "ollama"` |
| `ollama_host` | `[llm]` | `"http://localhost:11434"` | Ollama daemon URL |
| `claude_model` | `[llm]` | `"claude-haiku-4-5"` | Claude model to use when `backend = "claude"` |
| `root` | `[output]` | `"~/Downloads"` | Root directory for invoice output |
| `subdir_template` | `[output]` | `"{mailbox_name}/{year}"` | Subdirectory pattern under `root` |
| `state_db_path` | top-level | `"~/.sparkcli/state.db"` | SQLite DB for dedup state |
| `himalaya_config_path` | top-level | `"~/.config/sparkcli/himalaya.toml"` | Path for the generated Himalaya config |

---

## 8. Spark "done" semantics

When sparkcli archives a validated email, it calls Himalaya to move that message to the Gmail archive
folder (`[Gmail]/All Mail`). This is the standard Gmail archive IMAP operation — the same move that
Spark Mail for macOS performs internally when you mark an email as "done".

At the next sync, Spark interprets this IMAP state and shows the email as done in your inbox.
No Spark CLI, no Spark Pro plan, and no Spark-specific API are required — sparkcli works entirely
through standard IMAP.

**French Gmail locale note:** The archive folder name is locale-dependent in Gmail.
If your Gmail interface is in French, set:

```toml
gmail_archive_folder = "[Gmail]/Tous les messages"
```

in each `[[mailboxes]]` block. The default `"[Gmail]/All Mail"` applies to English-locale Gmail accounts.

---

## 9. Troubleshooting

### `sparkcli: config error: config file not found`

Create the config file:

```bash
mkdir -p ~/.config/sparkcli
cp config.toml.example ~/.config/sparkcli/config.toml
```

Then edit it with your Gmail addresses.

### `FAIL Himalaya binary not found` (doctor)

Install Himalaya:

```bash
brew install himalaya
```

### `FAIL Himalaya config not found` (doctor)

Generate the Himalaya config from your `config.toml`:

```bash
sparkcli init-himalaya --config ~/.config/sparkcli/config.toml
```

### `FAIL Ollama is not running` (doctor)

Start the Ollama daemon:

```bash
ollama serve
```

Or open the Ollama desktop app if you installed it from <https://ollama.ai>.

### `FAIL Ollama model not found: qwen2.5vl:7b` (doctor)

Pull the vision model (requires ~5 GB disk space and download time):

```bash
ollama pull qwen2.5vl:7b
```

### `FAIL IMAP unreachable: imap.gmail.com:993` (doctor)

- Check your internet connection.
- Verify `imap_host` and `imap_port` in `config.toml` are `"imap.gmail.com"` and `993`.
- Ensure 2FA is enabled on the Gmail account (required to generate App Passwords).

### `IMAP authentication failed` / App Password rejected

- Regenerate the App Password at <https://myaccount.google.com/apppasswords>
  (existing passwords cannot be retrieved again — you must generate a new one).
- Make sure you copied the password **without spaces**. Google displays it as `xxxx xxxx xxxx xxxx` —
  copy all 16 characters with no spaces.
- Confirm `password_source` in `config.toml` matches where you stored the password (`"env"` or `"keyring"`).
- If using `password_source = "env"`, verify the env var name is `SPARKCLI_<NAME>_APP_PASSWORD`
  where `<NAME>` is your mailbox `name` uppercased (e.g., `SPARKCLI_BOITE1_APP_PASSWORD`).

### `OAuth required` / Account requires OAuth

This means the account is a Google Workspace account, not a personal `@gmail.com`.
OAuth support is deferred to v2. Only personal Gmail accounts work with App Passwords in v1.

### Himalaya JSON parse errors or unexpected output

Ensure you installed Himalaya via `brew install himalaya` (version 1.0 or later).
Older versions have a different JSON output format. Check with `himalaya --version`.

---

## 10. Roadmap v2

- Scheduled runs via cron or launchd (macOS daemon)
- OCR fallback for image-only PDFs (scanned invoices without a text layer)
- Support for `.docx` and image attachments (JPG/PNG invoices)
- OAuth2 for Google Workspace accounts
- Web UI for invoice validation (instead of terminal prompt)

---

## 11. Credits

- [Himalaya](https://pimalaya.org/himalaya/) — open-source email CLI by Soywod
- [Ollama](https://ollama.ai) — local LLM runner
- [Anthropic Claude](https://anthropic.com) — cloud LLM backend option
- Built with [uv](https://docs.astral.sh/uv/), [Typer](https://typer.tiangolo.com/),
  [Pydantic](https://docs.pydantic.dev/), [PyMuPDF](https://pymupdf.readthedocs.io/)

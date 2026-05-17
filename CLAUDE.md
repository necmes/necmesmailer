# sparkCli — Claude Workspace Instructions

## Project Snapshot

**What:** Outil Python CLI macOS local qui automatise le traitement des factures reçues sur 2 comptes Gmail perso via [Himalaya](https://pimalaya.org/himalaya/) (CLI Rust open-source) + analyse LLM des PDF (Ollama local, switchable Claude API). Workflow human-in-the-loop : l'outil propose, l'utilisateur valide par IDs (`OK` / `KO 3 4 7 9`), seules les détections validées sont archivées Gmail (= "done" dans Spark Mail au prochain sync).

**Core value:** Une commande lancée à la main produit `~/Downloads/Boitemail{N}/YYYY/YYYY-MM-DD SOCIETE.pdf` correctement nommés, et archive Gmail (= "done" Spark) uniquement les emails validés par l'utilisateur.

**Stack:** Python 3.12+, uv (`uv init --package`), typer, pydantic-settings, **Himalaya CLI (sous-process, IMAP/JMAP)**, pymupdf, ollama (qwen2.5vl:7b), anthropic SDK (claude-haiku-4-5), sqlite3 stdlib.

**Pivot 2026-05-12 :** Spark CLI Readdle abandonné (Pro plan €22/mois + capacités triage fragiles) → Himalaya retenu (gratuit, IMAP direct, mature). "Done" Spark sur Gmail = archive IMAP (move vers `[Gmail]/All Mail`), donc Himalaya `message move` reproduit l'effet visuel sans dépendre de Spark CLI.

## GSD Workflow

This project uses the **GSD (Get Shit Done)** workflow. Planning artifacts live in `.planning/` (gitignored — `commit_docs=false`).

**Key files:**
- `.planning/PROJECT.md` — project context, core value, key decisions
- `.planning/REQUIREMENTS.md` — v1 requirements with REQ-IDs (VAL/CFG/MAIL/PDF/LLM/NAME/UI/DONE/STATE/CLI/DOC), traceability table
- `.planning/ROADMAP.md` — 5 phases, dependencies, success criteria
- `.planning/STATE.md` — project memory / current focus
- `.planning/research/` — STACK, FEATURES, ARCHITECTURE, PITFALLS, SUMMARY
- `.planning/config.json` — workflow config (mode=yolo, granularity=coarse, parallel, balanced models, research+plan_check+verifier on, commit_docs=false)

**Workflow:** YOLO mode (auto-approve, no per-step confirmation), coarse granularity, parallel plan execution, research before each phase, plan-checker + verifier active.

## Phase Order (from ROADMAP.md)

1. **Foundation** — uv scaffold, config, secrets, SQLite state, `necmesmailer doctor` pre-flight gates (Himalaya / Ollama / IMAP)
2. **Mail Access** — Himalaya adapter (Python wrapper around binary), email listing on 2 Gmail INBOX, PDF attachment download to controlled temp dir
3. **LLM Classification** — PDF processing, LLM backend abstraction (Ollama + Claude), structured `InvoiceMetadata`
4. **Validation & Archival** — filename construction, collision suffix, interactive `OK`/`KO <ids>`, Gmail archive via Himalaya, full CLI
5. **Documentation & Polish** — README install guide (Himalaya + Ollama + App Password), backend-switch docs

Phase 4 is the highest-risk integration phase. Phase 1 `necmesmailer doctor` validates Himalaya install + Ollama + IMAP reachability before any integration code.

## Critical Constraints

- **Himalaya CLI** = primary mail adapter. Install via `brew install himalaya`. Invoked as sub-process from Python, JSON output parsed.
- **2 Gmail perso (`@gmail.com`)** avec 2FA → auth via **Gmail App Password** (16 chars). Pas d'OAuth v1. Pas de Workspace v1.
- **"Done" Spark sur Gmail = archive IMAP** (move vers `[Gmail]/All Mail`). Donc `himalaya message move <id> "[Gmail]/All Mail"` produit l'effet "done" visible dans Spark au sync.
- **LLM backend abstraction** is load-bearing: Ollama default, Claude API switch via config — never refactor the business code when switching.
- **Archive Gmail only after user validation** — anti-feature explicit: never archive without the human gate.
- **macOS Unicode normalization NFC** for filenames (accents in company names).
- **Date ambiguity** (FR/EN `05/06/2026`) surfaced via `date_ambiguous: bool` flag — never silently chosen.
- **Image-only PDFs** detected and flagged (not silently sent blank to LLM) — OCR fallback deferred to v2.
- **Himalaya config isolation** : necmesmailer utilise son propre `--config` path pour ne pas interférer avec un usage Himalaya interactif côté user.

## Next Commands

- `/gsd-progress` — see current state and route to next action
- `/gsd-discuss-phase 1` — gather context on Phase 1 before planning
- `/gsd-plan-phase 1` — skip discussion, plan Phase 1 directly
- `/gsd-execute-phase 1` — execute current plan
- `/gsd-help` — full GSD command list

## Style

- Python : type hints partout, ruff + black, pydantic v2 pour data models
- CLI : Typer (sous-commandes `run`, `doctor`, futures `install-launchd` etc.)
- Logs : structured, un bloc par étape (fetch / analyze / validate / archive)
- Tests : pytest, mock LLM + mock MailAdapter pour unit, smoke contre vraie boîte mail en intégration
- Secrets : jamais en clair dans le repo, `.env` git-ignoré ou macOS Keychain via `keyring`

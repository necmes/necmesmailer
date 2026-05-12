# sparkCli — Claude Workspace Instructions

## Project Snapshot

**What:** Outil Python CLI macOS local qui automatise le traitement des factures reçues sur 2 boîtes mail (Gmail + IMAP générique) via Spark CLI (Readdle) + analyse LLM des PDF (Ollama local, switchable Claude API). Workflow human-in-the-loop : l'outil propose, l'utilisateur valide par IDs (`OK` / `KO 3 4 7 9`), seules les détections validées sont marquées "done" dans Spark.

**Core value:** Une commande lancée à la main produit `~/Downloads/Boitemail{N}/YYYY/YYYY-MM-DD SOCIETE.pdf` correctement nommés, et marque "done" uniquement les emails validés par l'utilisateur.

**Stack:** Python 3.12+, uv, typer, pydantic-settings, imap-tools, pymupdf/pdfplumber, ollama (qwen2.5vl:7b), anthropic SDK (claude-haiku-4-5), sqlite3 stdlib, Spark CLI (readdle/spark-cli-skills).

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

1. **Foundation** — uv scaffold, config, secrets, SQLite state, `sparkcli doctor` pre-flight gates
2. **Mail Access** — MailAdapter ABC, Spark CLI + IMAP integration, PDF attachment download to controlled temp dir
3. **LLM Classification** — PDF processing, LLM backend abstraction (Ollama + Claude), structured `InvoiceMetadata`
4. **Validation & Archival** — filename construction, collision suffix, interactive `OK`/`KO <ids>`, mark-done, full CLI
5. **Documentation & Polish** — README install guide, backend-switch docs

Phase 4 is the highest-risk integration phase. Phase 1 `sparkcli doctor` MUST validate the Spark CLI Pro plan write access before any other code is written — if Pro plan is unavailable, the project is blocked.

## Critical Constraints

- **Spark CLI Pro plan required** for `spark action markAsDone` write op. Free plan is read-only. This is a hard dependency.
- **Gmail Workspace App Passwords deprecated Sept 2024** — OAuth required for Workspace accounts. Personal Gmail App Passwords still work.
- **LLM backend abstraction** is load-bearing: Ollama default, Claude API switch via config — never refactor the business code when switching.
- **Mark-done only after user validation** — anti-feature explicit: never mark done without the human gate.
- **macOS Unicode normalization NFC** for filenames (accents in company names).
- **Date ambiguity** (FR/EN `05/06/2026`) surfaced via `date_ambiguous: bool` flag — never silently chosen.
- **Image-only PDFs** detected and flagged (not silently sent blank to LLM) — OCR fallback deferred to v2.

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

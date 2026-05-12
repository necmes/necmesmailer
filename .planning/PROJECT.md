# sparkCli — Auto-classement factures email

## What This Is

Outil Python local macOS qui automatise le traitement des factures reçues sur deux boîtes mail surveillées. Récupère les emails avec pièces jointes via le Spark CLI (Readdle), fait analyser les PDF par un LLM (Ollama local par défaut, switchable Claude API) pour confirmer qu'il s'agit bien de factures et extraire le nom de la société émettrice, puis renomme et range chaque facture sous `~/Downloads/Boitemail{N}/YYYY/YYYY-MM-DD SOCIETE.pdf`. Une fois les factures détectées, l'outil propose à l'utilisateur une validation par IDs ; après confirmation, il marque les emails correspondants comme "done" dans Spark.

Public : utilisateur unique (le propriétaire des boîtes mail), qui veut éliminer le travail manuel de download / renommage / classement / archivage des factures pro et perso.

## Core Value

**Une commande lancée à la main produit un dossier `Factures/YYYY/` propre avec des PDF correctement nommés `YYYY-MM-DD SOCIETE.pdf`, et marque dans Spark comme "done" seulement les emails dont l'utilisateur a validé le traitement.**

Si tout le reste casse mais que ce flow manuel-puis-validé fonctionne sur les deux boîtes, l'outil délivre sa valeur.

## Requirements

### Validated

<!-- Shipped and confirmed valuable. -->

(None yet — ship to validate)

### Active

<!-- Current scope. Building toward these. -->

- [ ] Lecture des emails de 2 boîtes (1 Gmail/Google Workspace + 1 IMAP générique) via Spark CLI
- [ ] Téléchargement de toutes les pièces jointes PDF des emails non-traités
- [ ] Analyse de chaque PDF par un LLM pour : (a) confirmer que c'est une facture, (b) extraire le nom de la société émettrice, (c) extraire la date de la facture
- [ ] Renommage au format `YYYY-MM-DD SOCIETE.pdf` (date issue de la facture, pas de l'email)
- [ ] Rangement dans `~/Downloads/Boitemail{N}/YYYY/` (un sous-dossier par boîte, un sous-dossier par année)
- [ ] Suffixe numérique en cas de collision (`YYYY-MM-DD SOCIETE (2).pdf`)
- [ ] Workflow de validation interactif : script liste les factures détectées avec un ID court, l'utilisateur répond `OK` (tout valider) ou `KO 3 4 7 9` (rejeter par IDs)
- [ ] Marquage "done" dans Spark uniquement pour les emails dont la facture a été validée par l'utilisateur
- [ ] Backend LLM pluggable : Ollama local par défaut, Claude API en switch (config + factory pattern)
- [ ] Documentation install Ollama macOS + modèle vision recommandé pour analyse PDF
- [ ] Lancement manuel via commande CLI (cron/launchd ajoutés plus tard si besoin)
- [ ] Config externe (boîtes mail, paths sortie, backend LLM, clés API) dans fichier dédié

### Out of Scope

<!-- Explicit boundaries. Includes reasoning to prevent re-adding. -->

- Cron / launchd automatique — décision explicite "manuel d'abord", à reconsidérer après usage réel
- Interface graphique — CLI suffit, l'utilisateur est à l'aise terminal
- Gestion multi-utilisateurs — outil personnel, une seule machine
- Traitement d'emails non-factures (tri général, réponses auto, digest) — focus uniquement factures pour v1
- Stockage cloud (iCloud Drive / Dropbox / Drive) — local Mac suffit, sync laissée à macOS si user place le dossier dans iCloud
- Notion lu/non-lu Spark — uniquement le flag "done"
- OCR de scans bitmap sans couche texte — supposé que les PDF de factures sont textuels ; cas image-only à revisiter si rencontré
- Détection de non-PDF (factures en .docx, images JPG/PNG) — v1 ne traite que PDF
- Web UI de validation — la validation passe par le terminal (prompt IDs)

## Context

- **Origine** : l'utilisateur reçoit régulièrement des factures (fournisseurs, abonnements, freelance) sur deux boîtes mail distinctes et perd du temps à les télécharger, renommer et classer à la main.
- **Outil de référence** : Spark by Readdle, déjà utilisé comme client mail, avec son concept "done" (différent de lu/non-lu) pour marquer un email traité.
- **Spark CLI** : utilisateur indique qu'un CLI officiel Readdle existe ; **à valider dès la phase recherche** — si absent ou trop limité, fallback IMAP direct devra être envisagé (la capacité "marquer done" est spécifique à Spark et risque de bloquer).
- **LLM local préféré** : volonté de tester Ollama en local pour confidentialité et coût zéro, avec voie de sortie facile vers Claude API si la qualité Ollama insuffisante sur l'extraction date/société.
- **Format de nommage** : `YYYY-MM-DD SOCIETE.pdf` — la date est celle de la facture (extraite du PDF), pas la date d'envoi de l'email.
- **Sortie** : `~/Downloads/Boitemail{N}/YYYY/` — un sous-dossier par boîte mail (numérotation ou nom à confirmer en config), partitionné par année.

## Constraints

- **Tech stack** : Python — choisi pour la richesse écosystème PDF (pypdf, pdfplumber), IMAP (imaplib), clients LLM (ollama, anthropic SDK), rapidité de dev.
- **Plateforme** : macOS local uniquement — l'outil dépend du Spark CLI Readdle qui est macOS (et iOS, mais script tourne sur Mac).
- **Dépendance externe critique** : Spark CLI Readdle — si l'API n'expose pas le flag "done" ou le download de PJ, l'architecture devra basculer en hybride (IMAP pour lecture/PJ + Spark CLI uniquement pour flag done) ou pure IMAP (et perte du flag done Spark).
- **LLM** : Ollama doit tourner localement (RAM/CPU disponibles côté Mac de l'user). Backend abstrait pour switch Claude API sans réécrire le code métier.
- **Budget** : zéro coût récurrent visé (Ollama local). Claude API uniquement si l'user l'active et fournit sa clé.
- **Sécurité** : credentials mail et clés API stockés hors du repo (config locale, keychain macOS ou fichier `.env` git-ignoré).
- **Idempotence** : relance manuelle ne doit pas re-traiter ce qui est déjà "done" dans Spark — la sélection des emails à traiter doit filtrer sur "non-done".

## Key Decisions

| Decision | Rationale | Outcome |
|----------|-----------|---------|
| Python comme langage | Écosystème PDF/IMAP/LLM riche, dev rapide | — Pending |
| Ollama local par défaut, Claude API switchable | Confidentialité + coût zéro en defaut, qualité en backup | — Pending |
| Lancement manuel d'abord (pas de cron v1) | Voir le comportement réel avant d'automatiser | — Pending |
| Validation utilisateur par IDs (`OK` / `KO 3 4 7 9`) | Filet humain avant de marquer "done" — risque faux positifs LLM | — Pending |
| Spark CLI Readdle comme intégration mail | Permet flag "done" natif Spark, requis par l'user | ⚠️ Revisit — à valider que CLI existe et expose les capacités nécessaires |
| Nom de fichier `YYYY-MM-DD SOCIETE.pdf`, date de la facture | Tri chronologique naturel, date métier > date d'envoi | — Pending |
| Sortie locale `~/Downloads/Boitemail{N}/YYYY/` | Local Mac, partitionné par boîte et année | — Pending |
| Suffixe numérique sur collision | Simple, pas de perte, lisible | — Pending |
| Scope v1 = factures uniquement | Focus, éviter dérive vers gestion mail générale | — Pending |

## Evolution

This document evolves at phase transitions and milestone boundaries.

**After each phase transition** (via `/gsd-transition`):

1. Requirements invalidated? → Move to Out of Scope with reason
2. Requirements validated? → Move to Validated with phase reference
3. New requirements emerged? → Add to Active
4. Decisions to log? → Add to Key Decisions
5. "What This Is" still accurate? → Update if drifted

**After each milestone** (via `/gsd-complete-milestone`):

1. Full review of all sections
2. Core Value check — still the right priority?
3. Audit Out of Scope — reasons still valid?
4. Update Context with current state

---
*Last updated: 2026-05-12 after initialization*

# sparkCli

Outil Python local macOS qui automatise le traitement des factures reçues sur Gmail :

1. Liste les emails INBOX (non-archivés) via Himalaya
2. Télécharge les pièces jointes PDF
3. Analyse chaque PDF via Ollama (local, gratuit) ou Claude API pour confirmer si c'est une facture et extraire société + date
4. Affiche une table proposée, te demande validation par IDs (`OK` / `KO 3 4 7`)
5. Archive sur disque les acceptés au format `YYYY-MM-DD SOCIETE.pdf` dans `~/Downloads/<MailboxName>/YYYY/`
6. Archive les emails côté Gmail (= "done" dans Spark Mail au prochain sync)

---

## Pré-requis

- macOS (Apple Silicon recommandé pour Ollama GPU Metal)
- Python 3.12+
- 2FA activée sur le ou les comptes Gmail

---

## Installation

### 1. Installer Homebrew (si pas déjà fait)

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

### 2. Installer Himalaya + Ollama + uv

```bash
brew install himalaya ollama
curl -LsSf https://astral.sh/uv/install.sh | sh   # uv (gestionnaire Python)
```

### 3. Démarrer Ollama en service

```bash
brew services start ollama
```

Vérif : `ollama --version` doit répondre sans warning "could not connect".

### 4. Pull les modèles Ollama

```bash
ollama pull qwen2.5vl:7b    # modèle vision (~6 Go) — pour PDFs scannés et qualité max
ollama pull qwen2.5:7b      # modèle texte (~5 Go) — fast path optionnel pour PDFs avec texte
```

⚠️ Il faut au moins le modèle vision. Le modèle texte est optionnel.

### 5. Installer necmesmailer depuis le repo

```bash
cd /chemin/vers/sparkCli
uv tool install .
```

Si `~/.local/bin` n'est pas dans ton `$PATH`, lance `uv tool update-shell` puis ouvre un nouveau terminal.

Vérif : `necmesmailer --version` doit afficher `necmesmailer 0.1.0`.

---

## Générer un Gmail App Password

Un **App Password** est un mot de passe spécifique à une app (16 caractères), distinct de ton mot de passe Google normal. C'est ce que necmesmailer (via Himalaya) utilise pour se connecter à Gmail en IMAP. Aucun OAuth nécessaire.

### Pré-requis Google

- 2FA (validation en 2 étapes) **doit être activée** sur le compte Gmail. Sans 2FA, Google refuse la génération d'App Password.

### Procédure

1. Ouvre [https://myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords) dans ton navigateur (sois connecté au compte Gmail à utiliser).

2. Si Google demande "Connectez-vous" → tape ton mot de passe normal + valide la 2FA.

3. Sur la page **Mots de passe d'application** :
   - Champ "Nom de l'application" : tape `necmesmailer` (ou ce que tu veux, juste un libellé).
   - Clique **Créer**.

4. Google affiche une chaîne **16 caractères** sur fond jaune, format `abcd efgh ijkl mnop` (4 blocs de 4 séparés par espaces).
   - **Copie-la immédiatement** — Google ne te la montrera plus jamais.
   - Les espaces sont juste cosmétiques — tu peux les inclure ou pas quand tu la rentres dans necmesmailer (necmesmailer strip les espaces).

5. Clique **OK** — Google enregistre l'App Password côté serveur.

### Révocation (si fuite)

Retourne sur [https://myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords), retrouve "necmesmailer", clique l'icône poubelle. Ton mot de passe Google principal reste inchangé, seul l'accès necmesmailer est coupé. Tu peux en regénérer une nouvelle à tout moment.

### Sécurité — bon à savoir

- Chaque App Password donne accès TOTAL à l'inbox Gmail (read + write + delete + move). Traite-la comme un secret de niveau "session login".
- necmesmailer la stocke dans le **macOS Keychain** (encrypté, protégé par ton login Mac) — jamais en clair sur disque, jamais loggée.

---

## Setup necmesmailer

### 1. `necmesmailer init` (1 fois)

```bash
necmesmailer init
```

Crée :
- `~/.config/necmesmailer/config.toml` — config de base (modèles Ollama, paths, etc.)
- `~/.necmesmailer/state.db` — DB SQLite locale (idempotence, suivi emails traités)

### 2. `necmesmailer add` (1 fois par compte Gmail)

```bash
necmesmailer add
```

Te prompt interactivement :

| Question | Réponse |
|----------|---------|
| **Mailbox name** | Court, lowercase (ex `perso`, `pro`, `factures`). Regex `[a-z0-9_-]+` |
| **Email** | `xxx@gmail.com` |
| **App Password** | Les 16 caractères générés à l'étape précédente (input caché) |
| **Password source** | `keyring` (recommandé — macOS Keychain) ou `env` (`.env` file) |
| **French locale?** | `y` si ta Gmail UI est en français (archive vers `[Gmail]/Tous les messages`) ; `N` si EN |

Effets :
- Stocke le password dans macOS Keychain via `security add-generic-password`
- Ajoute un `[[mailboxes]]` block dans `config.toml`
- Régénère `himalaya.toml` automatiquement

Répète `necmesmailer add` pour chaque compte Gmail à surveiller.

### 3. `necmesmailer doctor` (à chaque doute)

```bash
necmesmailer doctor
```

Vérifie les pré-requis :
1. Himalaya installé + version
2. `himalaya.toml` valide
3. Ollama démarré
4. Modèles Ollama pullés (text + vision)
5. IMAP reachable sur chaque compte configuré

Sortie attendue : `N pass, 0 fail, 0 skip`.

---

## Usage

### `necmesmailer run --dryrun` — Preview safe

```bash
necmesmailer run --dryrun
```

Fait :
- ✓ Liste emails INBOX Gmail
- ✓ Télécharge PJ PDF dans `/tmp/necmesmailer/<run_id>/`
- ✓ Classifie via LLM
- ✓ Affiche table proposée

**NE FAIT PAS** :
- ✗ Pas d'écriture fichier final dans `~/Downloads/`
- ✗ Pas d'archive Gmail
- ✗ Pas de prompt validation
- ✗ Pas de mutation state.db

Utilise ce mode pour vérifier que tout marche AVANT le live run.

### `necmesmailer run` — Live

```bash
necmesmailer run
```

Pipeline complète :
1. Fetch INBOX × N comptes
2. Download PJ PDF
3. Classify LLM
4. **Prompt validation** : table affichée, tu réponds :
   - `OK` → accepter tout
   - `KO 3 4 7` → rejeter les IDs 3, 4, 7 ; accepter le reste
   - `KO all` → tout rejeter
   - `cancel` ou `Ctrl-C` → abort, rien n'est fait
5. Pour les acceptés : écrit le fichier dans `~/Downloads/<MailboxName>/YYYY/YYYY-MM-DD SOCIETE.pdf`, archive l'email Gmail
6. Pour les rejetés : rien

Si une opération échoue après écriture fichier mais avant archive Gmail, le fichier reste sur disque et le run suivant retentera l'archive Gmail seul (résilience).

### `necmesmailer run --mailbox <nom>` — Une seule boîte

```bash
necmesmailer run --mailbox perso
```

Limite l'exécution à un compte spécifique (utile pour debug).

### Toutes les commandes

```bash
necmesmailer init                  # Crée config + state dir (1 fois)
necmesmailer add                   # Enregistre un compte Gmail (interactif)
necmesmailer doctor                # Vérifie pré-requis
necmesmailer init-himalaya         # Régénère himalaya.toml depuis config.toml (auto à chaque `add`)
necmesmailer run                   # Pipeline complète live
necmesmailer run --dryrun          # Preview sans écriture ni archive
necmesmailer run --mailbox <nom>   # Limite à un compte
necmesmailer --help                # Aide générale
necmesmailer <cmd> --help          # Aide d'une sous-commande
```

---

## Backend LLM : Ollama vs Claude

### Ollama local (défaut)

Gratuit, tout en local, GPU Metal sur Apple Silicon. Lent (~15-30s par PDF). Modèles configurables dans `~/.config/necmesmailer/config.toml` :

```toml
[llm]
backend = "ollama"
ollama_text_model = "qwen2.5vl:7b"     # PDFs avec couche texte
ollama_vision_model = "qwen2.5vl:7b"   # PDFs scannés/image-only
ollama_host = "http://localhost:11434"
```

Si `text_model == vision_model`, le backend envoie toujours text+image (qualité max). Si différent (ex text = `qwen2.5:7b`), utilise text-only pour PDFs textuels (rapide ~3-5s) et bascule sur vision pour image-only.

### Claude API (qualité top, ~1-2s/PDF)

1. Crée une clé API sur [console.anthropic.com](https://console.anthropic.com).
2. Stocke-la :
   ```bash
   echo 'ANTHROPIC_API_KEY=sk-ant-...' >> ~/.config/necmesmailer/.env
   chmod 600 ~/.config/necmesmailer/.env
   ```
3. Édite `~/.config/necmesmailer/config.toml` :
   ```toml
   [llm]
   backend = "claude"
   claude_model = "claude-haiku-4-5"
   ```
4. `necmesmailer doctor` pour vérifier.

Coût : ~$0.0008 par PDF avec claude-haiku-4-5. Négligeable pour quelques factures par semaine.

---

## Sécurité & vie privée

- App Passwords Gmail stockés dans macOS Keychain (encrypté) — jamais en clair.
- Clé Anthropic stockée dans `.env` (`chmod 600`) — git-ignoré.
- Aucune fuite mot de passe en logs ou en argv (`subprocess` list-argv only, jamais `shell=True`).
- Mode `--dryrun` ne touche rien côté Gmail ni filesystem ni state DB.
- Validation user obligatoire avant tout archive Gmail (filet humain).

---

## "Done" dans Spark Mail

necmesmailer archive l'email côté Gmail (move vers `[Gmail]/All Mail` ou `[Gmail]/Tous les messages` selon ta locale). Spark Mail détecte ça au prochain sync IMAP et affiche l'email comme **"done"** (= disparaît de l'inbox Spark, va dans "Done" / Archive). Pas de dépendance Spark CLI nécessaire — c'est l'opération IMAP standard qui produit cet effet visuel.

---

## Troubleshooting

| Symptôme | Solution |
|----------|----------|
| `command not found: necmesmailer` | `uv tool update-shell` puis ouvre nouveau terminal, OU utilise le path complet `~/.local/bin/necmesmailer` |
| `Ollama not running` | `brew services start ollama` |
| `Model qwen2.5vl:7b not found` | `ollama pull qwen2.5vl:7b` |
| Doctor "IMAP TCP+TLS fail" | Vérifie connexion internet + `imap.gmail.com:993` joignable (`nc -z imap.gmail.com 993`) |
| Run live échoue mid-flow, fichier écrit mais pas archivé Gmail | Normal — le fichier reste, le run suivant retente l'archive Gmail seul (status `archived_pending` dans state.db) |
| App Password rejetée à la connexion IMAP | Vérifie 2FA Google activée + App Password générée DEPUIS le compte Gmail à utiliser (pas un autre) |
| `necmesmailer add` → duplicate name | Le nom est déjà pris dans config.toml. Choisis-en un autre. |
| Run très lent (3-5 min ou plus) | Bottleneck Ollama local. Switch sur Claude API pour ~1-2s/PDF (voir section Backend) |

---

## Stack technique

| Composant | Rôle |
|-----------|------|
| **Himalaya** (Rust, brew) | CLI IMAP/JMAP — fetch + download + archive |
| **Ollama** (brew) + qwen2.5vl:7b | LLM vision local — classification factures |
| **Anthropic SDK** | Backend alternatif Claude API |
| **uv** (astral.sh) | Toolchain Python — install via `uv tool install` |
| **Typer** | CLI framework |
| **pydantic-settings** | Config TOML + env vars + Pydantic v2 |
| **PyMuPDF** | Extraction texte + rendering image PDF |
| **SQLite** (stdlib) | State DB locale (`~/.necmesmailer/state.db`) |
| **macOS Keychain** (`security`) | Stockage encrypté des App Passwords |

---

## Roadmap v2 (idées)

- Cron / launchd auto
- OCR Tesseract fallback pour PDFs image-only (au lieu de vision LLM lourd)
- Support `.docx`, `.png`, `.jpg`
- Web UI de validation
- Multi-machines avec sync state.db
- OAuth2 Gmail (pour comptes Google Workspace)

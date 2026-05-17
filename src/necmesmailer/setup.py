"""necmesmailer setup helpers — init_config() and add_mailbox().

Implements the logic for `necmesmailer init` and `necmesmailer add` commands.
No shell=True anywhere: subprocess calls use list argv only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Literal

import tomli_w

from necmesmailer.himalaya_config import write_himalaya_config


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG_PATH = Path("~/.config/necmesmailer/config.toml")
_DEFAULT_STATE_DIR = Path("~/.necmesmailer")
_NAME_RE = re.compile(r"^[a-z0-9_-]+$")

# ---------------------------------------------------------------------------
# Starter config template
# ---------------------------------------------------------------------------

_STARTER_CONFIG: dict = {
    "mailboxes": [],
    "llm": {
        "backend": "ollama",
        "ollama_text_model": "qwen2.5:7b",
        "ollama_vision_model": "qwen2.5vl:7b",
        "ollama_host": "http://localhost:11434",
        "claude_model": "claude-haiku-4-5",
    },
    "output": {
        "root": "~/Downloads",
        "subdir_template": "{mailbox_name}/{year}",
    },
    "state_db_path": "~/.necmesmailer/state.db",
    # himalaya_config_path is set dynamically below relative to config dir
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def init_config(config_path: Path, *, force: bool = False) -> Path:
    """Create a starter config.toml at config_path.

    Steps:
    1. mkdir parent directory (parents=True, exist_ok=True)
    2. If file exists and not force → raise FileExistsError
    3. Write starter config (empty mailboxes, default [llm], [output], paths)
    4. Create ~/.necmesmailer/ state dir

    Returns the resolved config path.
    """
    resolved = config_path.expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)

    if resolved.exists() and not force:
        raise FileExistsError(
            f"Config already exists at {resolved}. "
            "Use --force to overwrite (DANGER: loses existing mailboxes)."
        )

    # Build starter config dict; himalaya path relative to config parent dir
    himalaya_path = str(resolved.parent / "himalaya.toml")
    # Use ~ form if path is under home
    home = Path.home()
    try:
        himalaya_rel = "~/" + str(Path(himalaya_path).relative_to(home))
    except ValueError:
        himalaya_rel = himalaya_path

    cfg: dict = {
        "mailboxes": [],
        "llm": {
            "backend": "ollama",
            "ollama_text_model": "qwen2.5:7b",
            "ollama_vision_model": "qwen2.5vl:7b",
            "ollama_host": "http://localhost:11434",
            "claude_model": "claude-haiku-4-5",
        },
        "output": {
            "root": "~/Downloads",
            "subdir_template": "{mailbox_name}/{year}",
        },
        "state_db_path": "~/.necmesmailer/state.db",
        "himalaya_config_path": himalaya_rel,
    }

    # tomli_w.dumps({'mailboxes': []}) writes "mailboxes = []" which conflicts with
    # [[mailboxes]] array-of-tables blocks we append later. So we write the non-mailbox
    # sections with tomli_w and add a placeholder comment for the mailboxes section.
    cfg_without_mailboxes = {k: v for k, v in cfg.items() if k != "mailboxes"}
    body = tomli_w.dumps(cfg_without_mailboxes)
    header = "# necmesmailer config — managed by `necmesmailer init` / `necmesmailer add`\n\n"
    mailboxes_comment = "# Add mailboxes with: necmesmailer add\n# [[mailboxes]] blocks will appear here\n\n"
    resolved.write_text(header + mailboxes_comment + body, encoding="utf-8")

    # Create state dir
    state_dir = Path("~/.necmesmailer").expanduser()
    state_dir.mkdir(parents=True, exist_ok=True)

    return resolved


def _validate_name(name: str) -> None:
    """Raise ValueError if name doesn't match ^[a-z0-9_-]+$."""
    if not _NAME_RE.match(name):
        raise ValueError(
            f"Invalid mailbox name '{name}'. "
            "Name must match ^[a-z0-9_-]+$ (lowercase letters, digits, hyphens, underscores)."
        )


def _validate_password(password: str) -> str:
    """Strip spaces (Google App Password display format) and validate 16 chars.

    Returns the stripped password.
    Raises ValueError if stripped length != 16.
    """
    stripped = password.replace(" ", "")
    if len(stripped) != 16:
        raise ValueError(
            f"Invalid App Password: expected 16 characters after stripping spaces, "
            f"got {len(stripped)}. Google App Passwords are exactly 16 characters."
        )
    return stripped


def _store_keyring(service: str, account: str, secret: str) -> None:
    """Store ``secret`` in macOS Keychain via ``security add-generic-password``.

    Generic helper — both app-password and Pennylane-token call sites use it.
    Uses list argv (T-04-02-02 — no ``shell=True``).

    Args:
        service: Keychain service id (the ``-s`` flag value). Examples:
            ``"necmesmailer-boite1"`` (app-password legacy) /
            ``"necmesmailer"`` (Pennylane token; account encodes mailbox).
        account: Keychain account id (the ``-a`` flag value). Examples:
            email address (app-password) / ``"pennylane:<mailbox>:api-token"``.
        secret: Secret value to store.

    The ``-U`` flag upserts so re-runs replace prior values atomically.
    """
    cmd = [
        "security",
        "add-generic-password",
        "-s",
        service,
        "-a",
        account,
        "-w",
        secret,
        "-U",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        # NEVER include `secret` in the error message — T-05-02-04 / T-03-01-03
        raise RuntimeError(
            f"Keychain error (exit {proc.returncode}): {proc.stderr.strip()}"
        )


def _store_env(config_path: Path, var_name: str, secret: str) -> None:
    """Append ``var_name=secret`` to ``<config_dir>/.env`` and chmod 0o600.

    Generic helper — both app-password (``NECMESMAILER_<NAME>_APP_PASSWORD``) and
    Pennylane-token (``NECMESMAILER_<NAME>_PENNYLANE_TOKEN``) call sites use it.

    Args:
        config_path: Path to ``config.toml`` (used to derive the .env directory).
        var_name: Environment variable name (e.g. ``"NECMESMAILER_BOITE1_PENNYLANE_TOKEN"``).
        secret: Value to assign (raw string — caller is responsible for stripping
            whitespace if the source format allows it).
    """
    env_file = config_path.expanduser().parent / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    line = f"{var_name}={secret}\n"
    # Append (create if missing)
    with env_file.open("a", encoding="utf-8") as f:
        f.write(line)
    # chmod 600 (owner read/write only) — re-applied after every append.
    env_file.chmod(0o600)


def _read_toml_raw(config_path: Path) -> dict:
    """Read config.toml as raw dict using stdlib tomllib."""
    return tomllib.loads(config_path.read_text(encoding="utf-8"))


def _write_toml_with_mailbox(config_path: Path, new_mailbox: dict) -> None:
    """Append a [[mailboxes]] block to config_path using tomli_w.

    Reads the existing file, appends the new mailbox, writes back preserving
    top-level structure. Comments in the header are preserved because we
    append the new block as a text snippet after the existing content.
    """
    existing_text = config_path.read_text(encoding="utf-8")

    # Build the new [[mailboxes]] block as text (avoids rewriting whole file)
    block_lines = ["\n[[mailboxes]]"]
    for key, value in new_mailbox.items():
        if isinstance(value, str):
            block_lines.append(f'{key} = "{value}"')
        elif isinstance(value, bool):
            block_lines.append(f"{key} = {str(value).lower()}")
        elif isinstance(value, int):
            block_lines.append(f"{key} = {value}")
        else:
            block_lines.append(f'{key} = "{value}"')
    block_text = "\n".join(block_lines) + "\n"

    config_path.write_text(existing_text + block_text, encoding="utf-8")


def _detect_gmail_archive_folder(
    himalaya_config_path: Path, mailbox_name: str
) -> str | None:
    """Probe Gmail via Himalaya for the locale-correct All Mail folder name.

    Runs `himalaya folder list --output json -a <mailbox>` and returns the name
    of the folder whose IMAP attributes include the `\\All` flag. Gmail exposes
    this folder under different names per locale:
    - EN: `[Gmail]/All Mail`
    - FR: `[Gmail]/Tous les messages`
    - DE: `[Gmail]/Alle Nachrichten`
    - ES: `[Gmail]/Todos`
    - etc.

    Returns the detected name, or None if the probe fails (subprocess error,
    JSON parse error, no `\\All` folder, network unreachable, etc.). Callers
    fall back to a sensible default when None is returned.

    No shell=True; list argv only (T-04-02-02).
    """
    cmd = [
        "himalaya",
        "--config",
        str(himalaya_config_path.expanduser()),
        "folder",
        "list",
        "-a",
        mailbox_name,
        "--output",
        "json",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    # Himalaya 1.x JSON shape: list of {name, desc} where desc holds IMAP attrs
    # as a comma-joined string (e.g. "\\All, \\HasNoChildren"). Future versions
    # may use a `flags` or `attributes` key — be defensive across both shapes.
    if not isinstance(payload, list):
        return None
    for f in payload:
        if not isinstance(f, dict):
            continue
        name = f.get("name")
        if not isinstance(name, str):
            continue
        # Look at all string-shaped fields that could hold IMAP attributes.
        haystack_parts: list[str] = []
        for key in ("desc", "flags", "attributes", "attrs"):
            v = f.get(key)
            if isinstance(v, str):
                haystack_parts.append(v)
            elif isinstance(v, list):
                haystack_parts.extend(str(x) for x in v)
        haystack = " ".join(haystack_parts)
        if "\\All" in haystack:
            return name
    return None


def _rewrite_archive_folder_for_last_mailbox(
    config_path: Path, new_folder: str
) -> None:
    """Rewrite the `gmail_archive_folder` line in the LAST `[[mailboxes]]` block.

    Called by `add_mailbox` after the new mailbox block has been appended and
    the actual archive folder name was empirically detected. The new block is
    always at the end of the file (append-only writer in `_write_toml_with_mailbox`),
    so we locate the LAST `[[mailboxes]]` marker and substitute the field within
    that trailing block only — leaving earlier mailboxes untouched.
    """
    text = config_path.read_text(encoding="utf-8")
    last_idx = text.rfind("[[mailboxes]]")
    if last_idx < 0:
        return
    head = text[:last_idx]
    tail = text[last_idx:]
    new_tail, n = re.subn(
        r'gmail_archive_folder = "[^"]*"',
        f'gmail_archive_folder = "{new_folder}"',
        tail,
        count=1,
    )
    if n:
        config_path.write_text(head + new_tail, encoding="utf-8")


def add_mailbox(
    config_path: Path,
    *,
    name: str,
    email: str,
    password: str,
    password_source: Literal["keyring", "env"],
    french_locale: bool = False,
) -> int:
    """Add a new mailbox to config_path and regenerate himalaya.toml.

    Validates name, password; stores secret; appends TOML block; regenerates himalaya.

    Returns:
        Total mailbox count after addition.

    Raises:
        FileNotFoundError: if config_path doesn't exist
        ValueError: on invalid name / password / duplicate name
        RuntimeError: on keychain error
    """
    resolved = config_path.expanduser()
    if not resolved.exists():
        raise FileNotFoundError(
            f"No config found at {resolved}. Run `necmesmailer init` first."
        )

    # Validate inputs
    _validate_name(name)
    clean_password = _validate_password(password)

    # Load current config to check for duplicates
    raw = _read_toml_raw(resolved)
    existing_names = [mb.get("name") for mb in raw.get("mailboxes", [])]
    if name in existing_names:
        raise ValueError(f"Mailbox '{name}' already exists. Use a different name.")

    # Store secret. App-password keyring service is namespaced per-mailbox
    # (legacy: ``necmesmailer-<name>``); the env-var name is upper-cased.
    if password_source == "keyring":
        _store_keyring(f"necmesmailer-{name}", email, clean_password)
    else:  # env
        _store_env(resolved, f"NECMESMAILER_{name.upper()}_APP_PASSWORD", clean_password)

    # Build mailbox dict
    archive_folder = (
        "[Gmail]/Tous les messages" if french_locale else "[Gmail]/All Mail"
    )
    new_mb: dict = {
        "name": name,
        "email": email,
        "auth_type": "app-password",
        "password_source": password_source,
        "imap_host": "imap.gmail.com",
        "imap_port": 993,
        "gmail_archive_folder": archive_folder,
    }

    # Append mailbox block to TOML
    _write_toml_with_mailbox(resolved, new_mb)

    # Reload settings to regenerate himalaya config
    # Use load_settings to get a valid SparkCliSettings instance
    from necmesmailer.config import load_settings

    settings = load_settings(resolved)
    write_himalaya_config(settings)

    # Auto-detect the locale-correct Gmail All Mail folder name. Gmail exposes
    # the all-messages folder under different names per locale (FR, DE, ES, …).
    # Probe via `himalaya folder list` and substitute the placeholder set above
    # with the empirically-detected name. On failure, keep whatever the
    # placeholder is (the explicit `french_locale=True` path remains honored).
    detected = _detect_gmail_archive_folder(settings.himalaya_config_path, name)
    if detected and detected != archive_folder:
        _rewrite_archive_folder_for_last_mailbox(resolved, detected)
        # Reload so the returned SparkCliSettings reflects the corrected folder.
        settings = load_settings(resolved)

    return len(settings.mailboxes)


# ---------------------------------------------------------------------------
# Phase 5 / Plan 05-02 — Pennylane attach helpers (D-08, D-09, D-10)
# ---------------------------------------------------------------------------


def mailbox_exists(config_path: Path, name: str) -> bool:
    """Return True iff ``name`` matches a ``[[mailboxes]]`` block in config.toml."""
    resolved = config_path.expanduser()
    if not resolved.exists():
        return False
    raw = _read_toml_raw(resolved)
    existing_names = [mb.get("name") for mb in raw.get("mailboxes", [])]
    return name in existing_names


def add_pennylane_to_mailbox(
    config_path: Path,
    *,
    name: str,
    token: str,
    token_source: Literal["keyring", "env"],
) -> None:
    """Attach a Pennylane API token to an existing mailbox (D-09 / CFG-06).

    The token itself is NEVER persisted to TOML — only the
    ``pennylane_token_source`` literal. Token storage backends per D-10:

      env:     ``NECMESMAILER_<NAME_UPPER>_PENNYLANE_TOKEN`` in ``<dir>/.env``
      keyring: service=``necmesmailer``, account=``pennylane:<name>:api-token``

    The TOML rewrite uses ``tomllib.loads`` + ``tomli_w.dumps`` + atomic
    ``os.replace`` (T-05-02-05). Header comments are lost — acceptable per
    PATTERNS.md ``setup.py`` / D-09. Sibling ``[[mailboxes]]`` entries are
    preserved byte-for-byte modulo TOML formatting.

    Raises:
        FileNotFoundError: config_path does not exist.
        ValueError: name fails regex validation OR mailbox does not exist.
        RuntimeError: keychain storage failed.
    """
    resolved = config_path.expanduser()
    if not resolved.exists():
        raise FileNotFoundError(
            f"No config found at {resolved}. Run `necmesmailer init` first."
        )
    # T-05-02-05 — validate-then-side-effect ordering.
    _validate_name(name)

    raw = _read_toml_raw(resolved)
    mailboxes = raw.get("mailboxes", [])
    target_idx = next(
        (i for i, mb in enumerate(mailboxes) if mb.get("name") == name),
        None,
    )
    if target_idx is None:
        raise ValueError(f"Mailbox {name!r} does not exist; cannot attach Pennylane.")

    # Store the token FIRST so a TOML rewrite failure doesn't leave a dangling
    # `pennylane_token_source` pointing at a missing secret.
    if token_source == "keyring":
        _store_keyring("necmesmailer", f"pennylane:{name}:api-token", token)
    else:  # env
        _store_env(resolved, f"NECMESMAILER_{name.upper()}_PENNYLANE_TOKEN", token)

    # Mutate the target mailbox dict, then re-serialize the whole document.
    mailboxes[target_idx]["pennylane_token_source"] = token_source
    raw["mailboxes"] = mailboxes
    new_toml = tomli_w.dumps(raw)

    # Atomic write — tmp file in same directory + os.replace (T-05-02-05).
    tmp_path = resolved.with_suffix(resolved.suffix + ".tmp")
    tmp_path.write_text(new_toml, encoding="utf-8")
    os.replace(tmp_path, resolved)

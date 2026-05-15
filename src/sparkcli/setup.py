"""sparkcli setup helpers — init_config() and add_mailbox().

Implements the logic for `sparkcli init` and `sparkcli add` commands.
No shell=True anywhere: subprocess calls use list argv only.
"""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path
from typing import Literal

import tomli_w

from sparkcli.himalaya_config import write_himalaya_config


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG_PATH = Path("~/.config/sparkcli/config.toml")
_DEFAULT_STATE_DIR = Path("~/.sparkcli")
_NAME_RE = re.compile(r"^[a-z0-9_-]+$")

# ---------------------------------------------------------------------------
# Starter config template
# ---------------------------------------------------------------------------

_STARTER_CONFIG: dict = {
    "mailboxes": [],
    "llm": {
        "backend": "ollama",
        "ollama_text_model": "qwen2.5:7b","ollama_vision_model": "qwen2.5vl:7b",
        "ollama_host": "http://localhost:11434",
        "claude_model": "claude-haiku-4-5",
    },
    "output": {
        "root": "~/Downloads",
        "subdir_template": "{mailbox_name}/{year}",
    },
    "state_db_path": "~/.sparkcli/state.db",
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
    4. Create ~/.sparkcli/ state dir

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
            "ollama_text_model": "qwen2.5:7b","ollama_vision_model": "qwen2.5vl:7b",
            "ollama_host": "http://localhost:11434",
            "claude_model": "claude-haiku-4-5",
        },
        "output": {
            "root": "~/Downloads",
            "subdir_template": "{mailbox_name}/{year}",
        },
        "state_db_path": "~/.sparkcli/state.db",
        "himalaya_config_path": himalaya_rel,
    }

    # tomli_w.dumps({'mailboxes': []}) writes "mailboxes = []" which conflicts with
    # [[mailboxes]] array-of-tables blocks we append later. So we write the non-mailbox
    # sections with tomli_w and add a placeholder comment for the mailboxes section.
    cfg_without_mailboxes = {k: v for k, v in cfg.items() if k != "mailboxes"}
    body = tomli_w.dumps(cfg_without_mailboxes)
    header = "# sparkcli config — managed by `sparkcli init` / `sparkcli add`\n\n"
    mailboxes_comment = "# Add mailboxes with: sparkcli add\n# [[mailboxes]] blocks will appear here\n\n"
    resolved.write_text(header + mailboxes_comment + body, encoding="utf-8")

    # Create state dir
    state_dir = Path("~/.sparkcli").expanduser()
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


def _store_keyring(name: str, email: str, password: str) -> None:
    """Store password in macOS Keychain via `security add-generic-password`.

    Uses list argv — no shell=True.
    """
    cmd = [
        "security",
        "add-generic-password",
        "-s", f"sparkcli-{name}",
        "-a", email,
        "-w", password,
        "-U",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Keychain error (exit {proc.returncode}): {proc.stderr.strip()}"
        )


def _store_env(config_path: Path, name: str, password: str) -> None:
    """Append env var to config_path.parent/.env and chmod 600."""
    env_file = config_path.expanduser().parent / ".env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    var_name = f"SPARKCLI_{name.upper()}_APP_PASSWORD"
    line = f"{var_name}={password}\n"
    # Append (create if missing)
    with env_file.open("a", encoding="utf-8") as f:
        f.write(line)
    # chmod 600 (owner read/write only)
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
            f"No config found at {resolved}. Run `sparkcli init` first."
        )

    # Validate inputs
    _validate_name(name)
    clean_password = _validate_password(password)

    # Load current config to check for duplicates
    raw = _read_toml_raw(resolved)
    existing_names = [mb.get("name") for mb in raw.get("mailboxes", [])]
    if name in existing_names:
        raise ValueError(
            f"Mailbox '{name}' already exists. Use a different name."
        )

    # Store secret
    if password_source == "keyring":
        _store_keyring(name, email, clean_password)
    else:  # env
        _store_env(resolved, name, clean_password)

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
    from sparkcli.config import load_settings

    settings = load_settings(resolved)
    write_himalaya_config(settings)

    return len(settings.mailboxes)

"""necmesmailer sink — factory dispatch on per-mailbox pennylane_token_source.

T-05-01-01: the resolved token NEVER appears in any raised ``ConfigError``
message. Error text references only the mailbox name (public) and the
token-source LITERAL ('env' / 'keyring'), never the token value.

Secret resolution lives in this module (the boundary), NOT inside
:class:`PennylaneSinkAdapter.__init__` — mirrors ``llm/factory.py`` line 41
where ``claude_api_key.get_secret_value()`` is unwrapped at the factory.
"""

from __future__ import annotations

from necmesmailer.config import (
    ConfigError,
    MailboxConfig,
    PennylaneConfig,
    get_mailbox_pennylane_token,
)
from necmesmailer.sink.adapter import InvoiceSinkAdapter
from necmesmailer.sink.noop import NoopSinkAdapter


def _resolve_pennylane_adapter() -> type:
    """Lazy import — PennylaneSinkAdapter ships in Plan 05-02.

    Kept in a single dedicated helper so tests can monkeypatch this resolver
    to simulate "Plan 05-02 not yet shipped" or "downstream raised after token
    resolution" scenarios without touching the runtime import path.
    """
    from necmesmailer.sink.pennylane import PennylaneSinkAdapter

    return PennylaneSinkAdapter


def make_sink(
    mailbox: MailboxConfig, pennylane_cfg: PennylaneConfig
) -> InvoiceSinkAdapter:
    """Return the configured sink for ``mailbox``.

    Args:
        mailbox: per-mailbox config — its ``pennylane_token_source`` drives dispatch.
        pennylane_cfg: top-level Pennylane API client config (base URL etc.).

    Returns:
        :class:`NoopSinkAdapter` when ``mailbox.pennylane_token_source is None``;
        :class:`PennylaneSinkAdapter` (resolved lazily) when a token resolves.

    Raises:
        ConfigError: when ``pennylane_token_source`` is set but the env var /
            keyring entry resolves to ``None`` — the user must run
            ``necmesmailer add <mailbox-name>`` to re-attach the Pennylane token.
            The error message references the mailbox name and the source literal
            ONLY; never the resolved token value (T-05-01-01).
    """
    if mailbox.pennylane_token_source is None:
        return NoopSinkAdapter()

    token = get_mailbox_pennylane_token(mailbox)
    if token is None:
        # The resolved token is `None` on this branch — there is no value to
        # leak. The error message uses only `mailbox.name` and the public
        # token-source literal.
        raise ConfigError(
            f"mailbox {mailbox.name!r} has "
            f"pennylane_token_source={mailbox.pennylane_token_source!r} "
            f"but token is unset. "
            f"Re-run `necmesmailer add {mailbox.name}` to attach Pennylane."
        )

    adapter_cls = _resolve_pennylane_adapter()
    return adapter_cls(
        token=token,
        base_url=pennylane_cfg.base_url,
        mailbox_name=mailbox.name,
    )

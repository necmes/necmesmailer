"""Tests for necmesmailer.sink.factory — make_sink dispatch.

Covers:
- mailbox.pennylane_token_source is None → NoopSinkAdapter
- env source + env var set → PennylaneSinkAdapter (skipped if Plan 05-02 not yet impl)
- keyring source + keyring mocked → PennylaneSinkAdapter (skipped if Plan 05-02 not yet impl)
- source set, token resolves to None → ConfigError mentioning necmesmailer add command
- ConfigError message NEVER contains a token value (T-05-01-01 regression)
- All return values isinstance(InvoiceSinkAdapter)
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from necmesmailer.config import ConfigError, MailboxConfig, PennylaneConfig
from necmesmailer.sink.adapter import InvoiceSinkAdapter
from necmesmailer.sink.factory import make_sink
from necmesmailer.sink.noop import NoopSinkAdapter


def _mailbox(token_source: str | None) -> MailboxConfig:
    return MailboxConfig(
        name="boite1",
        email="alice@gmail.com",
        password_source="env",
        pennylane_token_source=token_source,
    )


class TestMakeSink:
    def test_no_token_source_returns_noop(self) -> None:
        sink = make_sink(_mailbox(token_source=None), PennylaneConfig())
        assert isinstance(sink, NoopSinkAdapter)
        assert isinstance(sink, InvoiceSinkAdapter)

    def test_env_source_with_set_env_var_returns_pennylane_sink(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        try:
            from necmesmailer.sink.pennylane import PennylaneSinkAdapter  # noqa: F401
        except ImportError:
            pytest.skip("PennylaneSinkAdapter ships in Plan 05-02")
        monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", "tk-xyz")
        sink = make_sink(_mailbox("env"), PennylaneConfig())
        assert isinstance(sink, InvoiceSinkAdapter)
        assert type(sink).__name__ == "PennylaneSinkAdapter"

    def test_keyring_source_returns_pennylane_sink(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        try:
            from necmesmailer.sink.pennylane import PennylaneSinkAdapter  # noqa: F401
        except ImportError:
            pytest.skip("PennylaneSinkAdapter ships in Plan 05-02")
        with patch(
            "necmesmailer.config.keyring.get_password", return_value="tk-keyring"
        ) as mock_kp:
            sink = make_sink(_mailbox("keyring"), PennylaneConfig())
        assert isinstance(sink, InvoiceSinkAdapter)
        assert type(sink).__name__ == "PennylaneSinkAdapter"
        mock_kp.assert_called_once_with("necmesmailer", "pennylane:boite1:api-token")

    def test_source_set_but_token_missing_raises_config_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", raising=False)
        with pytest.raises(
            ConfigError, match=r"pennylane_token_source.*token is unset.*necmesmailer add"
        ):
            make_sink(_mailbox("env"), PennylaneConfig())

    def test_make_sink_error_message_never_contains_token_value(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """T-05-01-01: ConfigError message must not include the env-var VALUE.

        The token unset branch trivially passes (value is None). This test also
        exercises the *downstream* branch by monkeypatching the lazy adapter
        resolver to raise after token resolution — confirming the resolved token
        is not leaked into the rewrapped error.
        """
        secret_token = "tk-super-secret-leak-12345"
        monkeypatch.setenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", secret_token)

        def _raise_after_resolution() -> type:
            raise ConfigError("downstream blew up — should not leak token")

        monkeypatch.setattr(
            "necmesmailer.sink.factory._resolve_pennylane_adapter",
            _raise_after_resolution,
        )
        with pytest.raises(ConfigError) as exc_info:
            make_sink(_mailbox("env"), PennylaneConfig())
        assert secret_token not in str(exc_info.value)

    def test_make_sink_unset_branch_error_message_safe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ConfigError message references mailbox name + token-source LITERAL only."""
        monkeypatch.delenv("NECMESMAILER_BOITE1_PENNYLANE_TOKEN", raising=False)
        with pytest.raises(ConfigError) as exc_info:
            make_sink(_mailbox("env"), PennylaneConfig())
        msg = str(exc_info.value)
        assert "boite1" in msg
        assert "env" in msg
        # Public string literals only — no token-shaped values appear because
        # the value was None on this path.

    def test_returns_isinstance_invoice_sink_adapter_for_noop(self) -> None:
        assert isinstance(
            make_sink(_mailbox(None), PennylaneConfig()), InvoiceSinkAdapter
        )

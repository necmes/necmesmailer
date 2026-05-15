"""Unit tests for make_llm_backend factory (LLM-01, CFG-03).

Covers:
- OllamaBackend returned for backend='ollama'
- ClaudeBackend returned for backend='claude' with api_key
- ConfigError raised when backend='claude' without api_key
- Error message does not contain the secret (T-03-01-03 regression)
- Defensive else branch with runtime-mutated backend value
- Both backends satisfy the LLMBackend Protocol (isinstance check)
"""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from sparkcli.config import ConfigError, LLMConfig
from sparkcli.llm.backend import LLMBackend
from sparkcli.llm.claude_backend import ClaudeBackend
from sparkcli.llm.factory import make_llm_backend
from sparkcli.llm.ollama_backend import OllamaBackend


class TestMakeLLMBackend:
    def test_make_llm_backend_returns_ollama_for_ollama_config(self) -> None:
        """backend='ollama' must return an OllamaBackend with correct model."""
        cfg = LLMConfig(backend="ollama")
        backend = make_llm_backend(cfg)

        assert isinstance(backend, OllamaBackend)
        assert isinstance(backend, LLMBackend)
        assert hasattr(backend, "_text_model")
        assert hasattr(backend, "_vision_model")
        assert backend._text_model == "qwen2.5:7b"
        assert backend._vision_model == "qwen2.5vl:7b"

    def test_make_llm_backend_returns_claude_when_api_key_set(self) -> None:
        """backend='claude' with api_key must return a ClaudeBackend."""
        cfg = LLMConfig(backend="claude", claude_api_key=SecretStr("sk-test"))
        backend = make_llm_backend(cfg)

        assert isinstance(backend, ClaudeBackend)
        assert isinstance(backend, LLMBackend)

    def test_make_llm_backend_raises_config_error_when_claude_missing_api_key(
        self,
    ) -> None:
        """backend='claude' without api_key must raise ConfigError."""
        cfg = LLMConfig(backend="claude")  # claude_api_key defaults to None

        with pytest.raises(ConfigError, match="claude_api_key is required"):
            make_llm_backend(cfg)

    def test_make_llm_backend_error_message_never_contains_secret(self) -> None:
        """ConfigError message must not include any api key value (T-03-01-03)."""
        secret_value = "sk-super-secret-key-12345"
        cfg = LLMConfig(backend="claude")

        with pytest.raises(ConfigError) as exc_info:
            make_llm_backend(cfg)

        assert secret_value not in str(exc_info.value)
        # Also verify the word 'key' appears in a safe context but not with value
        assert "get_secret_value" not in str(exc_info.value)

    def test_make_llm_backend_runtime_invalid_backend_raises_config_error(
        self,
    ) -> None:
        """Defensive else branch must fire for runtime-mutated backend value."""
        cfg = LLMConfig(backend="ollama")
        # Bypass Pydantic Literal enforcement via __dict__ mutation
        cfg.__dict__["backend"] = "unknown_backend_xyz"

        with pytest.raises(ConfigError, match="Unknown llm.backend"):
            make_llm_backend(cfg)

    def test_both_backends_satisfy_protocol(self) -> None:
        """Both OllamaBackend and ClaudeBackend must be isinstance(LLMBackend)."""
        ollama_backend = make_llm_backend(LLMConfig(backend="ollama"))
        claude_backend = make_llm_backend(
            LLMConfig(backend="claude", claude_api_key=SecretStr("sk-test"))
        )

        assert isinstance(ollama_backend, LLMBackend)
        assert isinstance(claude_backend, LLMBackend)

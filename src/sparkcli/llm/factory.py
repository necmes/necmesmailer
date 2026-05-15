"""Factory for creating LLMBackend instances from LLMConfig.

Dispatches on settings.backend literal value. Never logs or exposes
settings.claude_api_key.get_secret_value() in error messages (T-03-01-03).
"""

from __future__ import annotations

from sparkcli.config import ConfigError, LLMConfig
from sparkcli.llm.backend import LLMBackend
from sparkcli.llm.claude_backend import ClaudeBackend
from sparkcli.llm.ollama_backend import OllamaBackend


def make_llm_backend(settings: LLMConfig) -> LLMBackend:
    """Create and return the configured LLMBackend.

    Args:
        settings: LLMConfig instance specifying the backend and its parameters.

    Returns:
        An OllamaBackend or ClaudeBackend satisfying the LLMBackend Protocol.

    Raises:
        ConfigError: if backend='claude' and claude_api_key is not set, or if
            the backend value is unknown (defensive: Pydantic already enforces
            Literal at parse time, but runtime mutation may bypass that check).
    """
    if settings.backend == "ollama":
        return OllamaBackend(
            host=settings.ollama_host,
            text_model=settings.ollama_text_model,
            vision_model=settings.ollama_vision_model,
        )

    elif settings.backend == "claude":
        if settings.claude_api_key is None:
            # T-03-01-03: error message MUST NOT include the key value
            raise ConfigError(
                "claude_api_key is required when llm.backend='claude'. "
                "Set ANTHROPIC_API_KEY in .env or pass via SPARKCLI_LLM__CLAUDE_API_KEY."
            )
        return ClaudeBackend(
            api_key=settings.claude_api_key.get_secret_value(),
            model=settings.claude_model,
        )

    else:
        raise ConfigError(
            f"Unknown llm.backend '{settings.backend}'. Must be 'ollama' or 'claude'."
        )

"""sparkcli.llm — LLM backend abstraction (LLM-01, LLM-02).

Public surface:
- InvoiceMetadata: Pydantic v2 model with all 9 fields
- LLMBackend: runtime-checkable Protocol
- LLMBackendError, OllamaUnavailableError, OllamaModelMissingError, ClaudeAuthError
- make_llm_backend: factory keyed on LLMConfig.backend
"""

from sparkcli.llm.backend import (
    ClaudeAuthError,
    LLMBackend,
    LLMBackendError,
    OllamaModelMissingError,
    OllamaUnavailableError,
)
from sparkcli.llm.factory import make_llm_backend
from sparkcli.llm.types import InvoiceMetadata

__all__ = [
    "ClaudeAuthError",
    "InvoiceMetadata",
    "LLMBackend",
    "LLMBackendError",
    "OllamaModelMissingError",
    "OllamaUnavailableError",
    "make_llm_backend",
]

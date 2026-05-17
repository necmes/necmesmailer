"""necmesmailer.sink — invoice sink adapter abstraction (SINK-01, SINK-02, SINK-04, SINK-07).

Public surface:
- InvoiceSinkAdapter: ABC bound to one mailbox at construction (D-14).
- InvoiceSinkError + six subclasses (SinkAuthError, SinkPermissionError,
  SinkValidationError, SinkRateLimitError, SinkTransportError, SinkConflictError).
- SinkPushResult: pydantic v2 result type.
- NoopSinkAdapter: default for mailboxes without Pennylane configured (D-11).
- make_sink: factory dispatch on per-mailbox pennylane_token_source.
"""

from necmesmailer.sink.adapter import (
    InvoiceSinkAdapter,
    InvoiceSinkError,
    SinkAuthError,
    SinkConflictError,
    SinkPermissionError,
    SinkRateLimitError,
    SinkSupplierNotFoundError,
    SinkTransportError,
    SinkValidationError,
)
from necmesmailer.sink.factory import make_sink
from necmesmailer.sink.noop import NoopSinkAdapter
from necmesmailer.sink.types import SinkPushResult

__all__ = [
    "InvoiceSinkAdapter",
    "InvoiceSinkError",
    "NoopSinkAdapter",
    "SinkAuthError",
    "SinkConflictError",
    "SinkPermissionError",
    "SinkPushResult",
    "SinkRateLimitError",
    "SinkSupplierNotFoundError",
    "SinkTransportError",
    "SinkValidationError",
    "make_sink",
]

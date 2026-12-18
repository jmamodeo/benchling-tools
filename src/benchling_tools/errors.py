"""Stable error codes for MCP response envelopes."""

from __future__ import annotations

from typing import Any


class BenchlingAgentError(Exception):
    """Base for all expected failures; subclasses set code.

    details must be JSON-safe and free of secrets since it is emitted in the envelope.
    """

    code = "benchling_error"

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}
        self.retryable = retryable


class ValidationError(BenchlingAgentError):
    """Caller input or a change specification is invalid."""

    code = "validation_error"


class AuthenticationError(BenchlingAgentError):
    """Credentials are missing, rejected or could not be exchanged for a token."""

    code = "authentication_error"


class AccessError(BenchlingAgentError):
    """Authenticated but not permitted to access the resource."""

    code = "access_denied"


class NotFoundError(BenchlingAgentError):
    """The requested resource does not exist."""

    code = "not_found"


class ResultsTableMissingError(NotFoundError):
    """A results plan targets an entry that has no results table for the records' schema.

    Benchling needs the results table in the entry before results can be written to it.
    """

    code = "results_table_missing"


class ConflictError(BenchlingAgentError):
    """A plan precondition failed, e.g. the entry changed since the plan was made."""

    code = "conflict"


class ChecksumMismatchError(ConflictError):
    """Downloaded bytes do not match an expected checksum."""

    code = "checksum_mismatch"


class SizeMismatchError(ConflictError):
    """Downloaded bytes do not match an expected size."""

    code = "size_mismatch"


class UnsupportedError(BenchlingAgentError):
    """The operation or content type is not supported, or is unavailable on this tenant."""

    code = "unsupported_capability"


class UpstreamError(BenchlingAgentError):
    """The remote API failed or returned an unexpected response; may be retryable."""

    code = "upstream_error"


class ApiDriftError(UpstreamError):
    """Benchling rejected a method this client still sends. The published API has moved."""

    code = "api_drift"


class PartialCompletionError(BenchlingAgentError):
    """An apply finished only in part, or its outcome cannot be confirmed; inspect the journal."""

    code = "partial_or_unknown_completion"

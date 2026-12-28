# SPDX-License-Identifier: GPL-3.0-or-later
"""Typed, sanitized error taxonomy shared by the core and adapters.

Error messages must never contain credentials, tokens, cookies, raw URLs,
document contents or provider HTML. Use static, safe descriptions only.
"""

from __future__ import annotations

from typing import ClassVar


class FetcherError(Exception):
    """Base class for expected, sanitized application errors."""

    category: ClassVar[str] = "error"
    retryable: ClassVar[bool] = False

    def __init__(self, message: str = "") -> None:
        self.safe_message = message
        super().__init__(message)

    def __str__(self) -> str:
        if self.safe_message:
            return f"{self.category}: {self.safe_message}"
        return self.category


class InvalidConfiguration(FetcherError):
    """Configuration or adapter settings are invalid before any network access."""

    category: ClassVar[str] = "invalid_configuration"


class AuthenticationFailed(FetcherError):
    """Credentials were rejected; repeated login attempts are unsafe."""

    category: ClassVar[str] = "authentication_failed"


class ReauthenticationRequired(FetcherError):
    """An interactive challenge, MFA or expired session requires an operator."""

    category: ClassVar[str] = "reauthentication_required"


class RateLimited(FetcherError):
    """The provider requested a rate-limit cooldown."""

    category: ClassVar[str] = "rate_limited"
    retryable: ClassVar[bool] = True

    def __init__(self, retry_after_seconds: float | None = None) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__()


class TransientProviderError(FetcherError):
    """A bounded retry may succeed."""

    category: ClassVar[str] = "transient_provider_error"
    retryable: ClassVar[bool] = True


class ProviderChanged(FetcherError):
    """Page structure, authentication flow or response semantics changed."""

    category: ClassVar[str] = "provider_changed"


class DocumentUnavailable(FetcherError):
    """One document could not be retrieved; other documents can continue."""

    category: ClassVar[str] = "document_unavailable"


class InvalidDocument(FetcherError):
    """Downloaded or declared content failed validation."""

    category: ClassVar[str] = "invalid_document"


class DocumentBlocked(FetcherError):
    """A document was intentionally not published and needs operator attention."""

    category: ClassVar[str] = "blocked"

    def __init__(self, reason: str = "blocked") -> None:
        self.reason = reason
        super().__init__(reason)


class StorageError(FetcherError):
    """Local storage, staging or publication failed."""

    category: ClassVar[str] = "storage_error"


class CapacityExceeded(StorageError):
    """A configured byte limit or local capacity limit was exceeded."""

    category: ClassVar[str] = "capacity_exceeded"


class UnsupportedHandoffLayout(StorageError):
    """Staging and consume cannot support atomic no-clobber publication."""

    category: ClassVar[str] = "unsupported_handoff_layout"


class DestinationConflict(StorageError):
    """An existing destination does not match the pending document."""

    category: ClassVar[str] = "destination_conflict"


class InternalError(FetcherError):
    """An unexpected failure was converted into a sanitized account/document failure."""

    category: ClassVar[str] = "internal_error"


class StateError(FetcherError):
    """Persistent state is unavailable, corrupt or inconsistent."""

    category: ClassVar[str] = "state_error"


class StateConflict(StateError):
    """Configuration conflicts with an existing persistent account identity."""

    category: ClassVar[str] = "state_conflict"


class AccountLocked(FetcherError):
    """Another scheduled or manual run already owns this account lock."""

    category: ClassVar[str] = "account_locked"


class SchedulerLocked(FetcherError):
    """Another scheduler already owns this state directory."""

    category: ClassVar[str] = "scheduler_locked"

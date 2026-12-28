# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared typed models for the adapter boundary and orchestration core."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, NoReturn, Protocol

from .logging import SafeLogger


@dataclass(frozen=True)
class PortalDocument:
    """Metadata for one remote document discovered in an account inbox."""

    remote_id: str
    filename: str
    revision: str | None = None
    content_type: str | None = None
    created_at: datetime | None = None
    size_bytes: int | None = None


@dataclass(frozen=True)
class ListingIssue:
    """Sanitized adapter-reported coverage gap for one logical source."""

    source: str
    reason: str
    count: int = 1


class EnrollmentInteraction(Protocol):
    """Operator interaction used only during explicit authentication enrollment."""

    async def request_secret(self, label: str) -> str:
        """Prompt the operator for a non-persisted secret such as a one-time code."""
        ...

    async def confirm(self, label: str) -> bool:
        """Ask the operator an explicit yes/no question, defaulting to no."""
        ...


class SecretMap(Mapping[str, str]):
    """Immutable per-account secret mapping with redacted repr output."""

    __slots__ = ("_values",)

    def __init__(self, values: Mapping[str, str] | None = None) -> None:
        self._values: Mapping[str, str] = MappingProxyType(dict(values or {}))

    def __getitem__(self, key: str) -> str:
        return self._values[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def __repr__(self) -> str:
        return f"SecretMap(keys={sorted(self._values)!r}, values=<redacted>)"

    def __str__(self) -> str:
        return repr(self)

    def __reduce__(self) -> NoReturn:
        raise TypeError("secret mappings must not be serialized")


@dataclass(frozen=True)
class TimeoutPolicy:
    """Bounded per-operation limits supplied by the core."""

    request_timeout_seconds: int
    max_document_bytes: int
    max_attempts: int


@dataclass(frozen=True)
class AdapterContext:
    """Scoped input supplied to one adapter instance for one account."""

    account_id: str
    adapter_id: str
    settings: Mapping[str, object]
    secrets: SecretMap = field(repr=False)
    session_dir: Path
    logger: SafeLogger
    timeouts: TimeoutPolicy

    def __repr__(self) -> str:
        return (
            "AdapterContext("
            f"account_id={self.account_id!r}, adapter_id={self.adapter_id!r}, "
            "settings=<validated>, secrets=<redacted>, "
            f"session_dir={self.session_dir!r}, timeouts={self.timeouts!r})"
        )


@dataclass(frozen=True)
class AdapterDescriptor:
    """Public, non-secret description of a registered adapter."""

    adapter_id: str
    contract_version: int
    description: str
    required_secrets: tuple[str, ...]
    optional_secrets: tuple[str, ...]
    supported_content_types: tuple[str, ...]
    authentication_notes: str
    settings_schema: Mapping[str, Any]
    minimum_interval_seconds: int | None = None
    mandatory_minimum_interval_seconds: int | None = None
    supports_interactive_enrollment: bool = False

    def public_dict(self) -> dict[str, object]:
        properties = self.settings_schema.get("properties", {})
        settings_keys = sorted(properties) if isinstance(properties, Mapping) else []
        return {
            "adapter_id": self.adapter_id,
            "contract_version": self.contract_version,
            "description": self.description,
            "required_secrets": list(self.required_secrets),
            "optional_secrets": list(self.optional_secrets),
            "supported_content_types": list(self.supported_content_types),
            "authentication_notes": self.authentication_notes,
            "settings_keys": settings_keys,
            "minimum_interval_seconds": self.minimum_interval_seconds,
            "mandatory_minimum_interval_seconds": self.mandatory_minimum_interval_seconds,
            "supports_interactive_enrollment": self.supports_interactive_enrollment,
        }

    def __repr__(self) -> str:
        return (
            f"AdapterDescriptor(adapter_id={self.adapter_id!r}, "
            f"contract_version={self.contract_version!r})"
        )

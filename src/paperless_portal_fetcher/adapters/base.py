# SPDX-License-Identifier: GPL-3.0-or-later
"""Public adapter contract, version 1.

Provider adapters authenticate, enumerate documents, stream original bytes and
release resources. The core owns configuration, scheduling, retries, validation,
state, output paths and delivery. Adapters never write to Paperless directories
or read process environment variables directly.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from typing import Any, ClassVar

from ..core.models import (
    AdapterContext,
    AdapterDescriptor,
    EnrollmentInteraction,
    ListingIssue,
    PortalDocument,
    SecretMap,
    TimeoutPolicy,
)

_ADAPTER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
_SECRET_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class BaseAdapter(ABC):
    """Abstract contract implemented by every provider adapter."""

    adapter_id: ClassVar[str]
    contract_version: ClassVar[int] = 1
    description: ClassVar[str]
    required_secrets: ClassVar[tuple[str, ...]] = ()
    optional_secrets: ClassVar[tuple[str, ...]] = ()
    supported_content_types: ClassVar[tuple[str, ...]] = ()
    authentication_notes: ClassVar[str]
    minimum_interval_seconds: ClassVar[int | None] = None
    mandatory_minimum_interval_seconds: ClassVar[int | None] = None
    supports_interactive_enrollment: ClassVar[bool] = False

    def __init__(self, context: AdapterContext) -> None:
        self.context = context

    @classmethod
    @abstractmethod
    def settings_schema(cls) -> dict[str, Any]:
        """Declare the allowed adapter settings as a strict schema object."""

    @classmethod
    def descriptor(cls) -> AdapterDescriptor:
        """Build and validate the adapter's public descriptor."""

        descriptor = AdapterDescriptor(
            adapter_id=cls.adapter_id,
            contract_version=cls.contract_version,
            description=cls.description,
            required_secrets=tuple(cls.required_secrets),
            optional_secrets=tuple(cls.optional_secrets),
            supported_content_types=tuple(cls.supported_content_types),
            authentication_notes=cls.authentication_notes,
            settings_schema=dict(cls.settings_schema()),
            minimum_interval_seconds=cls.minimum_interval_seconds,
            mandatory_minimum_interval_seconds=cls.mandatory_minimum_interval_seconds,
            supports_interactive_enrollment=cls.supports_interactive_enrollment,
        )
        _validate_descriptor(descriptor)
        return descriptor

    @abstractmethod
    async def authenticate(self) -> None:
        """Establish or restore a valid isolated account session."""

    @abstractmethod
    def list_documents(self) -> AsyncIterator[PortalDocument]:
        """Enumerate all supported documents, including pagination."""

    @abstractmethod
    def download_document(self, document: PortalDocument) -> AsyncIterator[bytes]:
        """Stream the original document bytes or raise a typed error."""

    def listing_issues(self) -> tuple[ListingIssue, ...]:
        """Return sanitized coverage gaps observed during the latest listing."""

        return ()

    async def enroll_interactive(self, interaction: EnrollmentInteraction) -> None:
        """Perform explicit operator-controlled authentication enrollment."""

        from ..core.errors import InvalidConfiguration

        raise InvalidConfiguration("adapter does not support interactive enrollment")

    @abstractmethod
    async def close(self) -> None:
        """Close network/browser resources, including after failure."""


def _validate_descriptor(descriptor: AdapterDescriptor) -> None:
    from ..core.errors import InvalidConfiguration

    if _ADAPTER_ID_PATTERN.fullmatch(descriptor.adapter_id) is None:
        raise InvalidConfiguration("adapter ID must be a conservative lowercase slug")
    if descriptor.contract_version != 1:
        raise InvalidConfiguration("unsupported adapter contract version")
    if not descriptor.description.strip():
        raise InvalidConfiguration("adapter description must not be empty")
    if not descriptor.authentication_notes.strip():
        raise InvalidConfiguration("adapter authentication notes must not be empty")
    if not descriptor.supported_content_types:
        raise InvalidConfiguration("adapter must declare supported content types")
    all_secrets = descriptor.required_secrets + descriptor.optional_secrets
    if len(set(all_secrets)) != len(all_secrets):
        raise InvalidConfiguration("adapter secret names must be unique")
    for secret_name in all_secrets:
        if _SECRET_NAME_PATTERN.fullmatch(secret_name) is None:
            raise InvalidConfiguration("adapter secret names must be conservative lowercase slugs")
    if descriptor.settings_schema.get("type") != "object":
        raise InvalidConfiguration("adapter settings schema must describe an object")
    for field_name in ("minimum_interval_seconds", "mandatory_minimum_interval_seconds"):
        value = getattr(descriptor, field_name)
        if value is not None and (
            not isinstance(value, int) or isinstance(value, bool) or value <= 0
        ):
            raise InvalidConfiguration(f"adapter {field_name} must be a positive integer")
    if (
        descriptor.minimum_interval_seconds is not None
        and descriptor.mandatory_minimum_interval_seconds is not None
        and descriptor.minimum_interval_seconds < descriptor.mandatory_minimum_interval_seconds
    ):
        raise InvalidConfiguration(
            "adapter minimum interval must not be below its mandatory minimum"
        )


__all__ = [
    "AdapterContext",
    "BaseAdapter",
    "EnrollmentInteraction",
    "ListingIssue",
    "PortalDocument",
    "SecretMap",
    "TimeoutPolicy",
]

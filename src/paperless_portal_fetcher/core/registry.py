# SPDX-License-Identifier: GPL-3.0-or-later
"""Explicit adapter registry."""

from __future__ import annotations

from ..adapters.base import BaseAdapter
from .errors import InvalidConfiguration
from .models import AdapterContext, AdapterDescriptor


class AdapterRegistry:
    """Registry of bundled, explicitly registered adapter classes."""

    def __init__(self) -> None:
        self._classes: dict[str, type[BaseAdapter]] = {}
        self._descriptors: dict[str, AdapterDescriptor] = {}

    def register(self, adapter_class: type[BaseAdapter]) -> None:
        descriptor = adapter_class.descriptor()
        if descriptor.adapter_id in self._classes:
            raise InvalidConfiguration(
                f"adapter {descriptor.adapter_id!r} is registered more than once"
            )
        self._classes[descriptor.adapter_id] = adapter_class
        self._descriptors[descriptor.adapter_id] = descriptor

    def has(self, adapter_id: str) -> bool:
        return adapter_id in self._classes

    def descriptor(self, adapter_id: str) -> AdapterDescriptor:
        try:
            return self._descriptors[adapter_id]
        except KeyError as exc:
            raise InvalidConfiguration(f"unknown adapter {adapter_id!r}") from exc

    def descriptors(self) -> tuple[AdapterDescriptor, ...]:
        return tuple(self._descriptors[key] for key in sorted(self._descriptors))

    def adapter_class(self, adapter_id: str) -> type[BaseAdapter]:
        try:
            return self._classes[adapter_id]
        except KeyError as exc:
            raise InvalidConfiguration(f"unknown adapter {adapter_id!r}") from exc

    def create(self, adapter_id: str, context: AdapterContext) -> BaseAdapter:
        adapter_class = self.adapter_class(adapter_id)
        return adapter_class(context)

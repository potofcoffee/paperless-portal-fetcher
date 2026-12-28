# SPDX-License-Identifier: GPL-3.0-or-later
"""Bundled adapters and explicit registry construction."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .base import BaseAdapter

if TYPE_CHECKING:
    from ..core.registry import AdapterRegistry


def build_default_registry() -> AdapterRegistry:
    """Create a registry containing explicitly bundled adapters only."""

    from ..core.registry import AdapterRegistry
    from .fixture import FixtureAdapter

    registry = AdapterRegistry()
    registry.register(FixtureAdapter)
    return registry


__all__ = ["BaseAdapter", "build_default_registry"]

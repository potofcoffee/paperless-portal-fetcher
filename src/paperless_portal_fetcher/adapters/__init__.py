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
    from .pfarrverein_wuerttemberg import PfarrvereinWuerttembergAdapter
    from .vrk import VrkAdapter

    registry = AdapterRegistry()
    registry.register(FixtureAdapter)
    registry.register(VrkAdapter)
    registry.register(PfarrvereinWuerttembergAdapter)
    return registry


__all__ = ["BaseAdapter", "build_default_registry"]

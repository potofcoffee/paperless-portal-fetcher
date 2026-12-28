# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared pytest fixtures."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.helpers import Harness, MutableClock, create_harness


@pytest.fixture
def harness_factory(tmp_path: Path) -> Iterator[Callable[..., Harness]]:
    created: list[Harness] = []
    counter = [0]

    def factory(
        config_text: str,
        *,
        env: dict[str, str] | None = None,
        clock: MutableClock | None = None,
    ) -> Harness:
        counter[0] += 1
        harness = create_harness(
            tmp_path / f"case-{counter[0]}",
            config_text,
            env=env,
            clock=clock,
        )
        created.append(harness)
        return harness

    yield factory
    for harness in created:
        harness.close()

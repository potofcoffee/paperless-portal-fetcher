# SPDX-License-Identifier: GPL-3.0-or-later
"""Shared deterministic test harnesses."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from paperless_portal_fetcher.adapters import build_default_registry
from paperless_portal_fetcher.core.config import AppConfig, parse_config
from paperless_portal_fetcher.core.delivery import DeliveryManager
from paperless_portal_fetcher.core.registry import AdapterRegistry
from paperless_portal_fetcher.core.runner import Runner
from paperless_portal_fetcher.core.state import StateStore


class MutableClock:
    """Deterministic UTC clock for runner, state and scheduler tests."""

    def __init__(self, start: datetime | None = None) -> None:
        self.current = start or datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> None:
        utc_now = self.current.astimezone(UTC) + timedelta(seconds=seconds)
        self.current = utc_now.astimezone(self.current.tzinfo)


@dataclass
class Harness:
    root: Path
    handoff: Path
    data_dir: Path
    config_path: Path
    env: dict[str, str]
    config: AppConfig
    registry: AdapterRegistry
    store: StateStore
    delivery: DeliveryManager
    clock: MutableClock
    sleeps: list[float]
    runner: Runner
    _closed: bool = field(default=False, init=False)

    def write_config(self, config_text: str) -> None:
        self.config_path.write_text(config_text, encoding="utf-8")

    def reload(
        self,
        *,
        config_text: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        """Simulate a process restart against the same persistent directories."""

        self.store.close()
        if config_text is not None:
            self.write_config(config_text)
        if env is not None:
            self.env = dict(env)
        self.config = parse_config(self.config_path, environ=self.env, registry=self.registry)
        self.store = StateStore(self.data_dir)
        self._build_runner()

    def _build_runner(self) -> None:
        async def fake_sleep(delay: float) -> None:
            self.sleeps.append(delay)

        self.runner = Runner(
            config=self.config,
            registry=self.registry,
            store=self.store,
            delivery=self.delivery,
            now_fn=self.clock,
            sleep=fake_sleep,
            random_fn=lambda: 0.5,
            retry_base_seconds=1.0,
            retry_max_seconds=8.0,
        )

    def close(self) -> None:
        if not self._closed:
            self.store.close()
            self._closed = True


def config_yaml(
    accounts: list[dict[str, object]],
    defaults: dict[str, object] | None = None,
    adapters: dict[str, object] | None = None,
) -> str:
    payload: dict[str, object] = {"version": 1}
    if defaults is not None:
        payload["defaults"] = defaults
    if adapters is not None:
        payload["adapters"] = adapters
    payload["accounts"] = accounts
    return yaml.safe_dump(payload, sort_keys=False)


def create_harness(
    root: Path,
    config_text: str,
    *,
    env: dict[str, str] | None = None,
    clock: MutableClock | None = None,
    registry: AdapterRegistry | None = None,
) -> Harness:
    root.mkdir(parents=True, exist_ok=True)
    handoff = root / "handoff"
    (handoff / "staging").mkdir(parents=True, exist_ok=True)
    (handoff / "consume").mkdir(parents=True, exist_ok=True)
    data_dir = root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    config_path = root / "config.yaml"
    config_path.write_text(config_text, encoding="utf-8")
    environment = dict(env or {})
    actual_registry = registry or build_default_registry()
    config = parse_config(config_path, environ=environment, registry=actual_registry)
    store = StateStore(data_dir)
    delivery = DeliveryManager(handoff)
    actual_clock = clock or MutableClock()
    harness = Harness(
        root=root,
        handoff=handoff,
        data_dir=data_dir,
        config_path=config_path,
        env=environment,
        config=config,
        registry=actual_registry,
        store=store,
        delivery=delivery,
        clock=actual_clock,
        sleeps=[],
        runner=None,  # type: ignore[arg-type]
    )
    harness._build_runner()
    return harness

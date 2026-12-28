# SPDX-License-Identifier: GPL-3.0-or-later
"""Rolling timing gate, force semantics and provider cooldown tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from paperless_portal_fetcher.adapters.fixture import FixtureAdapter
from paperless_portal_fetcher.core.errors import InvalidConfiguration
from paperless_portal_fetcher.core.locking import account_lock
from paperless_portal_fetcher.core.registry import AdapterRegistry
from tests.helpers import Harness, MutableClock, config_yaml, create_harness

ENV = {
    "A_USER": "timing-user-a",
    "A_PASS": "timing-pass-a",
    "B_USER": "timing-user-b",
    "B_PASS": "timing-pass-b",
}


def _account(
    account_id: str,
    output: str,
    *,
    documents: list[dict[str, object]] | None = None,
    settings: dict[str, object] | None = None,
    password_env: str = "A_PASS",
    **extra: object,
) -> dict[str, object]:
    merged: dict[str, object] = {"documents": documents or []}
    if settings:
        merged.update(settings)
    account: dict[str, object] = {
        "id": account_id,
        "adapter": "fixture",
        "output": output,
        "secrets": {"username": "A_USER", "password": password_env},
        "settings": merged,
    }
    account.update(extra)
    return account


async def test_exact_minimum_interval_boundary_and_no_skip_success(
    harness_factory: Callable[..., Harness],
) -> None:
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
            )
        ],
        defaults={"interval_seconds": 60},
        adapters={"fixture": {"minimum_interval_seconds": 86400}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    first = await harness.runner.run_account("account-a", manual=True)
    assert first.ok is True
    assert first.status == "completed"
    gate = harness.store.get_gate("fixture", "account-a")
    assert gate is not None
    assert gate.last_success_at == clock.current

    clock.advance(86_399)
    early = await harness.runner.run_account("account-a", manual=True)
    assert early.ok is False
    assert early.status == "skipped"
    assert early.skip_reason == "minimum_interval"
    assert early.next_eligible_at == datetime(2026, 1, 2, 12, 0, tzinfo=UTC)
    record = harness.store.get_account("account-a")
    assert record is not None
    assert record.last_outcome == "skipped"
    assert record.last_skip_reason == "minimum_interval"
    unchanged_gate = harness.store.get_gate("fixture", "account-a")
    assert unchanged_gate is not None
    assert unchanged_gate.last_attempt_at == datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    assert unchanged_gate.last_success_at == datetime(2026, 1, 1, 12, 0, tzinfo=UTC)

    clock.advance(1)
    eligible = await harness.runner.run_account("account-a", manual=True)
    assert eligible.ok is True
    assert eligible.status == "completed"
    assert eligible.skipped == 1


async def test_longer_account_interval_wins_for_scheduled_cadence(
    harness_factory: Callable[..., Harness],
) -> None:
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                interval_seconds=172800,
                documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
            )
        ],
        adapters={"fixture": {"minimum_interval_seconds": 86400}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    assert harness.config.accounts[0].scheduled_interval_seconds == 172800
    first = await harness.runner.run_account("account-a", manual=False)
    assert first.status == "completed"

    clock.advance(86_400)
    early_scheduled = await harness.runner.run_account("account-a", manual=False)
    assert early_scheduled.status == "skipped"
    assert early_scheduled.skip_reason == "minimum_interval"
    assert early_scheduled.next_eligible_at == datetime(2026, 1, 3, 12, 0, tzinfo=UTC)

    # Manual invocation may run ahead of the longer account cadence but still
    # respects the minimum rolling interval.
    manual = await harness.runner.run_account("account-a", manual=True)
    assert manual.status == "completed"
    clock.advance(1)
    blocked_scheduled = await harness.runner.run_account("account-a", manual=False)
    assert blocked_scheduled.status == "skipped"
    assert blocked_scheduled.skip_reason == "minimum_interval"


async def test_independent_accounts_have_independent_gates(
    harness_factory: Callable[..., Harness],
) -> None:
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "a", "filename": "a.pdf"}],
            ),
            _account(
                "account-b",
                "person-b/inbox",
                documents=[{"remote_id": "b", "filename": "b.pdf"}],
                password_env="B_PASS",
            ),
        ],
        adapters={"fixture": {"minimum_interval_seconds": 86400}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    first_a = await harness.runner.run_account("account-a", manual=True)
    first_b = await harness.runner.run_account("account-b", manual=True)
    assert first_a.status == "completed"
    assert first_b.status == "completed"

    clock.advance(86_399)
    assert (await harness.runner.run_account("account-a", manual=True)).status == "skipped"
    assert (await harness.runner.run_account("account-b", manual=True)).status == "skipped"
    clock.advance(1)
    assert (await harness.runner.run_account("account-a", manual=True)).status == "completed"
    assert (await harness.runner.run_account("account-b", manual=True)).status == "completed"


async def test_dst_transition_uses_elapsed_utc_seconds(
    harness_factory: Callable[..., Harness],
) -> None:
    berlin = ZoneInfo("Europe/Berlin")
    # 2026-03-29 02:30 local does not exist; start before the spring transition.
    start = datetime(2026, 3, 28, 12, 0, tzinfo=berlin)
    clock = MutableClock(start)
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
            )
        ],
        adapters={"fixture": {"minimum_interval_seconds": 86400}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    assert (await harness.runner.run_account("account-a", manual=True)).status == "completed"

    clock.advance(86_399)
    # Local wall clock crosses DST; absolute elapsed seconds still gate exactly.
    assert clock.current.utcoffset() != start.utcoffset()
    early = await harness.runner.run_account("account-a", manual=True)
    assert early.status == "skipped"
    assert early.skip_reason == "minimum_interval"
    clock.advance(1)
    assert (await harness.runner.run_account("account-a", manual=True)).status == "completed"


async def test_clock_rollback_never_causes_early_run(
    harness_factory: Callable[..., Harness],
) -> None:
    start = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    clock = MutableClock(start)
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
            )
        ],
        adapters={"fixture": {"minimum_interval_seconds": 3600}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    assert (await harness.runner.run_account("account-a", manual=True)).status == "completed"
    clock.current = start - timedelta(hours=2)
    rolled_back = await harness.runner.run_account("account-a", manual=True)
    assert rolled_back.status == "skipped"
    assert rolled_back.skip_reason == "minimum_interval"
    assert rolled_back.next_eligible_at == start + timedelta(seconds=3600)
    clock.current = start + timedelta(seconds=3600)
    assert (await harness.runner.run_account("account-a", manual=True)).status == "completed"


async def test_failed_run_and_restart_consume_reserved_slot(
    harness_factory: Callable[..., Harness],
) -> None:
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    failing = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
                settings={"auth_failure": "invalid_credentials"},
            )
        ],
        adapters={"fixture": {"minimum_interval_seconds": 86400}},
    )
    harness = harness_factory(failing, env=ENV, clock=clock)
    failed = await harness.runner.run_account("account-a", manual=True)
    assert failed.status == "failed"
    gate = harness.store.get_gate("fixture", "account-a")
    assert gate is not None
    assert gate.last_attempt_at == clock.current
    assert gate.last_success_at is None

    clock.advance(86_399)
    harness.reload()
    skipped = await harness.runner.run_account("account-a", manual=True)
    assert skipped.status == "skipped"
    assert skipped.skip_reason == "minimum_interval"

    fixed = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
            )
        ],
        adapters={"fixture": {"minimum_interval_seconds": 86400}},
    )
    harness.reload(config_text=fixed)
    clock.advance(1)
    completed = await harness.runner.run_account("account-a", manual=True)
    assert completed.status == "completed"
    gate = harness.store.get_gate("fixture", "account-a")
    assert gate is not None
    assert gate.last_success_at == clock.current


async def test_force_only_bypasses_timing_gate_and_records_override(
    harness_factory: Callable[..., Harness],
) -> None:
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
            )
        ],
        adapters={"fixture": {"minimum_interval_seconds": 3600}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    assert (await harness.runner.run_account("account-a", manual=True)).status == "completed"
    clock.advance(100)
    forced = await harness.runner.run_account("account-a", manual=True, force=True)
    assert forced.status == "completed"
    gate = harness.store.get_gate("fixture", "account-a")
    assert gate is not None
    assert gate.last_force_at == clock.current
    assert gate.last_attempt_at == clock.current

    clock.advance(3599)
    blocked = await harness.runner.run_account("account-a", manual=True)
    assert blocked.status == "skipped"
    assert blocked.skip_reason == "minimum_interval"
    clock.advance(1)
    assert (await harness.runner.run_account("account-a", manual=True)).status == "completed"

    with pytest.raises(InvalidConfiguration, match="force"):
        await harness.runner.run_account("account-a", manual=False, force=True)


async def test_force_never_bypasses_provider_cooldown_pause_or_lock(
    harness_factory: Callable[..., Harness],
) -> None:
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    rate_limit = {
        "remote_id": "limited",
        "filename": "limited.pdf",
        "download_error": "rate_limited",
        "retry_after_seconds": 86400,
    }
    config = config_yaml(
        [
            _account(
                "cooldown-account",
                "person-cooldown/inbox",
                documents=[rate_limit],
            ),
            _account(
                "paused-account",
                "person-paused/inbox",
                documents=[{"remote_id": "paused", "filename": "p.pdf"}],
                settings={"auth_failure": "reauth_required"},
                password_env="B_PASS",
            ),
        ],
        defaults={"max_attempts": 1, "interval_seconds": 60},
        adapters={"fixture": {"minimum_interval_seconds": 3600}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    limited = await harness.runner.run_account("cooldown-account", manual=True)
    assert limited.status == "failed"
    assert limited.health == "cooldown"
    gate = harness.store.get_gate("fixture", "cooldown-account")
    assert gate is not None
    assert gate.provider_cooldown_until is not None
    clock.advance(3600)
    forced_cooldown = await harness.runner.run_account("cooldown-account", manual=True, force=True)
    assert forced_cooldown.status == "skipped"
    assert forced_cooldown.skip_reason == "provider_cooldown"
    assert forced_cooldown.next_eligible_at == gate.provider_cooldown_until

    paused = await harness.runner.run_account("paused-account", manual=True)
    assert paused.status == "blocked"
    clock.advance(1)
    forced_paused = await harness.runner.run_account("paused-account", manual=True, force=True)
    assert forced_paused.status == "blocked"
    assert forced_paused.skip_reason == "reauthentication_required"

    with account_lock(harness.store.locks_dir, "cooldown-account"):
        forced_locked = await harness.runner.run_account(
            "cooldown-account", manual=True, force=True
        )
    assert forced_locked.status == "skipped"
    assert forced_locked.skip_reason == "account_locked"


async def test_test_account_applies_gate_and_consumes_slot(
    harness_factory: Callable[..., Harness],
) -> None:
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
            )
        ],
        adapters={"fixture": {"minimum_interval_seconds": 3600}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    first_test = await harness.runner.test_account("account-a")
    assert first_test.status == "completed"
    assert first_test.ok is True
    assert first_test.listed == 1
    clock.advance(100)
    skipped_test = await harness.runner.test_account("account-a")
    assert skipped_test.status == "skipped"
    assert skipped_test.skip_reason == "minimum_interval"
    assert skipped_test.next_eligible_at == datetime(2026, 1, 1, 13, 0, tzinfo=UTC)
    skipped_fetch = await harness.runner.run_account("account-a", manual=True)
    assert skipped_fetch.status == "skipped"
    assert skipped_fetch.skip_reason == "minimum_interval"
    clock.advance(3500)
    assert (await harness.runner.test_account("account-a")).status == "completed"


async def test_concurrent_manual_and_scheduled_runs_reserve_only_once(
    harness_factory: Callable[..., Harness],
) -> None:
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
                settings={"list_delay_seconds": 0.05},
            )
        ],
        adapters={"fixture": {"minimum_interval_seconds": 3600}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    first, second = await asyncio.gather(
        harness.runner.run_account("account-a", manual=True),
        harness.runner.run_account("account-a", manual=False),
    )
    assert sorted(item.status for item in (first, second)) == ["completed", "skipped"]
    locked = next(item for item in (first, second) if item.status == "skipped")
    assert locked.skip_reason == "account_locked"
    gate = harness.store.get_gate("fixture", "account-a")
    assert gate is not None
    assert gate.last_attempt_at == clock.current


async def test_partial_and_blocked_runs_do_not_advance_last_success(
    harness_factory: Callable[..., Harness],
) -> None:
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    config = config_yaml(
        [
            _account(
                "partial-account",
                "person-partial/inbox",
                documents=[
                    {"remote_id": "good", "filename": "good.pdf"},
                    {
                        "remote_id": "html",
                        "filename": "bad.pdf",
                        "content": "html",
                    },
                ],
            )
        ],
        adapters={"fixture": {"minimum_interval_seconds": 3600}},
    )
    harness = harness_factory(config, env=ENV, clock=clock)
    partial = await harness.runner.run_account("partial-account", manual=True)
    assert partial.status == "partial"
    assert partial.ok is False
    gate = harness.store.get_gate("fixture", "partial-account")
    assert gate is not None
    assert gate.last_attempt_at == clock.current
    assert gate.last_success_at is None


def test_cli_fetch_force_semantics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from paperless_portal_fetcher.cli import main

    monkeypatch.setenv("A_USER", "cli-user")
    monkeypatch.setenv("A_PASS", "cli-pass")
    root = tmp_path / "deployment"
    handoff = root / "handoff"
    (handoff / "staging").mkdir(parents=True)
    (handoff / "consume").mkdir(parents=True)
    data = root / "data"
    data.mkdir(parents=True)
    config_path = root / "config.yaml"
    config_path.write_text(
        config_yaml(
            [
                _account(
                    "account-a",
                    "person-a/inbox",
                    documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
                )
            ],
            adapters={"fixture": {"minimum_interval_seconds": 3600}},
        ),
        encoding="utf-8",
    )
    args = [
        "--config",
        str(config_path),
        "--data-dir",
        str(data),
        "--handoff",
        str(handoff),
        "--log-level",
        "ERROR",
    ]
    assert main([*args, "fetch", "--all"]) == 0
    capsys.readouterr()
    assert main([*args, "fetch", "--all", "--force"]) == 1
    assert "--force is only supported" in capsys.readouterr().err
    assert main([*args, "fetch", "--account", "account-a"]) == 1
    skipped = capsys.readouterr().out
    assert '"skip_reason": "minimum_interval"' in skipped
    assert main([*args, "fetch", "--account", "account-a", "--force"]) == 0
    forced = capsys.readouterr().out
    assert '"outcome": "completed"' in forced


def test_cli_status_reports_outcomes_timing_and_incomplete_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    from paperless_portal_fetcher.cli import main

    monkeypatch.setenv("A_USER", "cli-user")
    monkeypatch.setenv("A_PASS", "cli-pass")
    root = tmp_path / "deployment"
    handoff = root / "handoff"
    (handoff / "staging").mkdir(parents=True)
    (handoff / "consume").mkdir(parents=True)
    data = root / "data"
    data.mkdir(parents=True)
    config_path = root / "config.yaml"
    config_path.write_text(
        config_yaml(
            [
                _account(
                    "account-a",
                    "person-a/inbox",
                    documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
                    interval_seconds=600,
                )
            ],
            adapters={"fixture": {"minimum_interval_seconds": 3600}},
        ),
        encoding="utf-8",
    )
    args = [
        "--config",
        str(config_path),
        "--data-dir",
        str(data),
        "--handoff",
        str(handoff),
        "--log-level",
        "ERROR",
    ]
    assert main([*args, "fetch", "--all"]) == 0
    capsys.readouterr()
    assert main([*args, "status"]) == 0
    payload = json.loads(capsys.readouterr().out)
    account = payload["accounts"][0]
    assert account["last_outcome"] == "completed"
    assert account["minimum_interval_seconds"] == 3600
    assert account["scheduled_interval_seconds"] == 3600
    assert account["last_success_at"] is not None
    assert account["next_eligible_at"] is not None
    assert account["last_force_at"] is None
    assert account["incomplete_sources"] == []


async def test_descriptor_declared_minimum_applies_to_second_adapter(
    tmp_path: Path,
) -> None:
    class TimedFixture(FixtureAdapter):
        adapter_id = "timed_fixture"
        description = "Deterministic fixture declaring a provider timing default."
        minimum_interval_seconds = 1800

    registry = AdapterRegistry()
    registry.register(TimedFixture)
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    config = config_yaml(
        [
            {
                "id": "timed-account",
                "adapter": "timed_fixture",
                "output": "timed/inbox",
                "secrets": {"username": "A_USER", "password": "A_PASS"},
                "settings": {"documents": []},
            }
        ],
        defaults={"interval_seconds": 60},
    )
    harness = create_harness(
        tmp_path / "timed",
        config,
        env=ENV,
        clock=clock,
        registry=registry,
    )
    try:
        assert harness.config.accounts[0].adapter_minimum_interval_seconds == 1800
        assert (
            await harness.runner.run_account("timed-account", manual=True)
        ).status == "completed"
        clock.advance(1799)
        skipped = await harness.runner.run_account("timed-account", manual=True)
        assert skipped.status == "skipped"
        assert skipped.skip_reason == "minimum_interval"
        clock.advance(1)
        assert (
            await harness.runner.run_account("timed-account", manual=True)
        ).status == "completed"
    finally:
        harness.close()


def test_cli_manual_fetch_respects_active_account_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from paperless_portal_fetcher.cli import main

    monkeypatch.setenv("A_USER", "cli-user")
    monkeypatch.setenv("A_PASS", "cli-pass")
    root = tmp_path / "deployment"
    handoff = root / "handoff"
    (handoff / "staging").mkdir(parents=True)
    (handoff / "consume").mkdir(parents=True)
    data = root / "data"
    data.mkdir(parents=True)
    config_path = root / "config.yaml"
    config_path.write_text(
        config_yaml(
            [
                _account(
                    "account-a",
                    "person-a/inbox",
                    documents=[{"remote_id": "doc-1", "filename": "a.pdf"}],
                )
            ],
            adapters={"fixture": {"minimum_interval_seconds": 3600}},
        ),
        encoding="utf-8",
    )
    args = [
        "--config",
        str(config_path),
        "--data-dir",
        str(data),
        "--handoff",
        str(handoff),
        "--log-level",
        "ERROR",
    ]
    with account_lock(data / "locks", "account-a"):
        assert main([*args, "fetch", "--account", "account-a"]) == 1
    output = capsys.readouterr().out
    assert '"status": "skipped"' in output
    assert '"skip_reason": "account_locked"' in output
    assert '"next_eligible_at"' in output
    # The failed lock attempt did not consume a timing slot.
    assert main([*args, "fetch", "--account", "account-a"]) == 0

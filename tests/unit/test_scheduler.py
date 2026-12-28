# SPDX-License-Identifier: GPL-3.0-or-later
"""Interval scheduler, failure isolation and lock tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta

import pytest

from paperless_portal_fetcher.core.errors import SchedulerLocked
from paperless_portal_fetcher.core.locking import scheduler_lock
from paperless_portal_fetcher.core.runner import AccountRunSummary
from paperless_portal_fetcher.core.scheduler import Scheduler
from tests.helpers import Harness, config_yaml

ENV = {
    "A_USER": "scheduler-user-a",
    "A_PASS": "scheduler-pass-a",
    "B_USER": "scheduler-user-b",
    "B_PASS": "scheduler-pass-b",
}


def _account(
    account_id: str,
    output: str,
    *,
    settings: dict[str, object] | None = None,
    password_env: str = "A_PASS",
) -> dict[str, object]:
    return {
        "id": account_id,
        "adapter": "fixture",
        "output": output,
        "secrets": {"username": "A_USER", "password": password_env},
        "settings": settings or {"documents": []},
    }


async def test_scheduler_runs_serially_and_continues_after_account_failure(
    harness_factory: Callable[..., Harness],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = config_yaml(
        [
            _account(
                "a-bad",
                "bad/inbox",
                settings={
                    "auth_failure": "invalid_credentials",
                    "documents": [{"remote_id": "bad-1", "filename": "bad.pdf"}],
                },
            ),
            _account(
                "b-good",
                "good/inbox",
                settings={"documents": [{"remote_id": "good-1", "filename": "good.pdf"}]},
                password_env="B_PASS",
            ),
        ],
        defaults={"interval_seconds": 60},
    )
    harness = harness_factory(config, env=ENV)
    stop_event = asyncio.Event()
    seen: list[str] = []
    original = harness.runner.run_account

    async def wrapper(account_id: str, *, manual: bool = False) -> AccountRunSummary:
        summary = await original(account_id, manual=manual)
        seen.append(account_id)
        if len(seen) >= 2:
            stop_event.set()
        return summary

    monkeypatch.setattr(harness.runner, "run_account", wrapper)
    scheduler = Scheduler(
        config=harness.config,
        runner=harness.runner,
        store=harness.store,
        now_fn=harness.clock,
    )
    await asyncio.wait_for(scheduler.run(stop_event), timeout=2.0)
    assert seen == ["a-bad", "b-good"]
    bad_record = harness.store.get_account("a-bad")
    good_record = harness.store.get_account("b-good")
    assert bad_record is not None and bad_record.health == "authentication_failed"
    assert good_record is not None and good_record.health == "healthy"
    assert harness.store.document_counts("b-good") == {"handed_off": 1}
    assert harness.store.document_counts("a-bad") == {}


async def test_scheduler_refuses_second_instance(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml([_account("a-empty", "empty/inbox")])
    harness = harness_factory(config, env=ENV)
    scheduler = Scheduler(
        config=harness.config,
        runner=harness.runner,
        store=harness.store,
        now_fn=harness.clock,
    )
    with scheduler_lock(harness.store.locks_dir), pytest.raises(SchedulerLocked):
        await scheduler.run(asyncio.Event())


async def test_scheduler_exits_gracefully_when_idle(
    harness_factory: Callable[..., Harness],
) -> None:
    harness = harness_factory(config_yaml([]), env=ENV)
    scheduler = Scheduler(
        config=harness.config,
        runner=harness.runner,
        store=harness.store,
        now_fn=harness.clock,
    )
    stop_event = asyncio.Event()
    task = asyncio.create_task(scheduler.run(stop_event))
    await asyncio.sleep(0)
    stop_event.set()
    await asyncio.wait_for(task, timeout=1.0)


async def test_scheduler_cancels_inflight_account_on_shutdown(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "slow",
                "slow/inbox",
                settings={
                    "list_delay_seconds": 5,
                    "documents": [{"remote_id": "slow-1", "filename": "slow.pdf"}],
                },
            )
        ],
        defaults={"interval_seconds": 60},
    )
    harness = harness_factory(config, env=ENV)
    scheduler = Scheduler(
        config=harness.config,
        runner=harness.runner,
        store=harness.store,
        now_fn=harness.clock,
    )
    stop_event = asyncio.Event()
    task = asyncio.create_task(scheduler.run(stop_event))
    await asyncio.sleep(0.05)
    assert task.done() is False
    stop_event.set()
    await asyncio.wait_for(task, timeout=1.0)
    assert list((harness.handoff / "consume").rglob("*")) == []
    assert list((harness.handoff / "staging").rglob("*")) == []
    with scheduler_lock(harness.store.locks_dir):
        pass
    # The cancelled account lock was released as well.
    from paperless_portal_fetcher.core.locking import account_lock

    with account_lock(harness.store.locks_dir, "slow"):
        pass


async def test_scheduler_next_due_policy(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml([_account("a-empty", "empty/inbox")], defaults={"interval_seconds": 600})
    harness = harness_factory(config, env=ENV)
    account = harness.config.accounts[0]
    now = harness.clock()
    explicit = now + timedelta(seconds=5000)
    base = AccountRunSummary(
        account_id="a-empty",
        status="completed",
        ok=True,
        health="healthy",
    )
    assert Scheduler._next_due(account, base, now) == now + timedelta(seconds=600)
    assert (
        Scheduler._next_due(
            account,
            AccountRunSummary(
                account_id="a-empty",
                status="completed",
                ok=True,
                health="healthy",
                next_due_at=explicit,
            ),
            now,
        )
        == explicit
    )
    assert Scheduler._next_due(
        account,
        AccountRunSummary(
            account_id="a-empty",
            status="skipped",
            ok=False,
            health="unknown",
            skip_reason="account_locked",
        ),
        now,
    ) == now + timedelta(seconds=10)
    assert Scheduler._next_due(
        account,
        AccountRunSummary(
            account_id="a-empty", status="blocked", ok=False, health="reauth_required"
        ),
        now,
    ) == now + timedelta(seconds=600)

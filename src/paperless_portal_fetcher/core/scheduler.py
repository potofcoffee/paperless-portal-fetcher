# SPDX-License-Identifier: GPL-3.0-or-later
"""Interval-based serial scheduler with per-account isolation."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from .config import AccountConfig, AppConfig
from .locking import scheduler_lock
from .logging import SafeLogger, get_logger
from .runner import AccountRunSummary, Runner
from .state import StateStore


def _utc_now() -> datetime:
    return datetime.now(UTC)


class Scheduler:
    """Runs due enabled accounts serially without catch-up storms on restart."""

    def __init__(
        self,
        *,
        config: AppConfig,
        runner: Runner,
        store: StateStore,
        logger: SafeLogger | None = None,
        now_fn: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.config = config
        self.runner = runner
        self.store = store
        self.logger = logger or get_logger("scheduler")
        self._now = now_fn

    @staticmethod
    def _next_due(account: AccountConfig, summary: AccountRunSummary, now: datetime) -> datetime:
        if summary.status == "skipped" and summary.skip_reason == "account_locked":
            return now + timedelta(seconds=min(float(account.scheduled_interval_seconds), 10.0))
        if summary.status == "blocked":
            return now + timedelta(seconds=account.scheduled_interval_seconds)
        if summary.next_due_at is not None:
            return summary.next_due_at
        return now + timedelta(seconds=account.scheduled_interval_seconds)

    async def run(self, stop_event: asyncio.Event) -> None:
        accounts = {account.id: account for account in self.config.enabled_accounts()}
        with scheduler_lock(self.store.locks_dir):
            now = self._now()
            next_due: dict[str, datetime] = {account_id: now for account_id in accounts}
            self.logger.info(
                "scheduler_started",
                operation="scheduler",
                status="running",
                accounts=len(accounts),
            )
            try:
                while not stop_event.is_set():
                    current = self._now()
                    due = [
                        account_id for account_id, due_at in next_due.items() if due_at <= current
                    ]
                    if due:
                        account_id = min(due, key=lambda item: (next_due[item], item))
                        run_task = asyncio.create_task(
                            self.runner.run_account(account_id, manual=False)
                        )
                        stop_wait = asyncio.create_task(stop_event.wait())
                        try:
                            done, _pending = await asyncio.wait(
                                {run_task, stop_wait},
                                return_when=asyncio.FIRST_COMPLETED,
                            )
                            if run_task in done:
                                summary = await run_task
                                after = self._now()
                                next_due[account_id] = self._next_due(
                                    accounts[account_id], summary, after
                                )
                            else:
                                run_task.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await run_task
                                self.logger.info(
                                    "account_run_cancelled",
                                    operation="scheduler",
                                    status="shutdown",
                                )
                                break
                        finally:
                            if not stop_wait.done():
                                stop_wait.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await stop_wait
                            if not run_task.done():
                                run_task.cancel()
                                with contextlib.suppress(asyncio.CancelledError):
                                    await run_task
                        continue
                    if not next_due:
                        await stop_event.wait()
                        continue
                    wake_at = min(next_due.values())
                    delay = max(0.001, (wake_at - current).total_seconds())
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=delay)
                    except TimeoutError:
                        continue
            finally:
                self.logger.info(
                    "scheduler_stopped",
                    operation="scheduler",
                    status="stopped",
                )

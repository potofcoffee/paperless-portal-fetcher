# SPDX-License-Identifier: GPL-3.0-or-later
"""Filesystem lock tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from paperless_portal_fetcher.core.errors import AccountLocked, SchedulerLocked
from paperless_portal_fetcher.core.locking import (
    account_lock,
    is_lock_held,
    scheduler_lock,
)


def test_account_lock_is_exclusive_and_released(tmp_path: Path) -> None:
    locks = tmp_path / "locks"
    with account_lock(locks, "account-a"):
        assert is_lock_held(locks / "account-account-a.lock")
        with pytest.raises(AccountLocked), account_lock(locks, "account-a"):
            pass
    assert not is_lock_held(locks / "account-account-a.lock")
    with account_lock(locks, "account-a"):
        pass


def test_scheduler_lock_is_exclusive(tmp_path: Path) -> None:
    locks = tmp_path / "locks"
    with scheduler_lock(locks):
        assert is_lock_held(locks / "scheduler.lock")
        with pytest.raises(SchedulerLocked), scheduler_lock(locks):
            pass

# SPDX-License-Identifier: GPL-3.0-or-later
"""Persistent state, migration, locking-relevant ledger and backup tests."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import paperless_portal_fetcher.core.state as state_module
from paperless_portal_fetcher.core.errors import StateConflict, StateError
from paperless_portal_fetcher.core.state import SCHEMA_VERSION, StateStore

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


def _create_account(store: StateStore, account_id: str = "account-a") -> None:
    store.ensure_account_identity(account_id, "fixture", f"output/{account_id}", now=NOW)


def _create_document(store: StateStore, local_key: str = "doc-1") -> state_module.DocumentRecord:
    _create_account(store)
    now = NOW
    return store.create_document(
        account_id="account-a",
        adapter_id="fixture",
        remote_id=local_key,
        revision=None,
        filename="invoice.pdf",
        content_type="application/pdf",
        declared_size=100,
        now=now,
    )


def test_schema_migration_creates_versioned_tables(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "data")
    try:
        assert store._current_version() == SCHEMA_VERSION
        rows = store._rows("SELECT version FROM schema_migrations ORDER BY version")
        assert [row["version"] for row in rows] == list(range(1, SCHEMA_VERSION + 1))
        assert store.get_gate("fixture", "missing") is None
        tables = {
            row["name"]
            for row in store._rows("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"accounts", "documents", "run_gates", "schema_migrations"} <= tables
    finally:
        store.close()


def test_migration_of_unversioned_database_creates_backup(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "state.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (0, 'old')")
        conn.commit()
    finally:
        conn.close()

    store = StateStore(data_dir)
    try:
        assert store._current_version() == SCHEMA_VERSION
        backups = list((data_dir / "backups").glob("pre-migration-*.sqlite3"))
        assert len(backups) == 1
        assert backups[0].stat().st_mode & 0o777 == 0o600
    finally:
        store.close()


def test_failed_migration_rolls_back_and_preserves_old_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "state.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (0, 'old')")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(state_module, "SCHEMA_VERSION", 2)
    monkeypatch.setitem(
        state_module._MIGRATIONS,
        1,
        (
            "CREATE TABLE should_rollback(id INTEGER PRIMARY KEY)",
            "THIS IS NOT VALID SQL",
        ),
    )
    with pytest.raises(StateError, match="migration"):
        StateStore(data_dir)
    conn = sqlite3.connect(db_path)
    try:
        version = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert version == 0
        assert "should_rollback" not in tables
    finally:
        conn.close()
    assert len(list((data_dir / "backups").glob("pre-migration-v0-*.sqlite3"))) == 1


def test_newer_schema_is_refused(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "state.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (99, 'future')")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(StateError, match="newer"):
        StateStore(data_dir)


def test_account_identity_is_stable_and_rejects_silent_reassignment(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "data")
    try:
        record, created = store.ensure_account_identity("account-a", "fixture", "out/a", now=NOW)
        assert created is True
        assert record.health == "unknown"
        again, created_again = store.ensure_account_identity(
            "account-a", "fixture", "out/a", now=NOW + timedelta(seconds=5)
        )
        assert created_again is False
        assert again.account_id == "account-a"
        with pytest.raises(StateConflict):
            store.ensure_account_identity("account-a", "other", "out/a", now=NOW)
        with pytest.raises(StateConflict):
            store.ensure_account_identity("account-a", "fixture", "out/b", now=NOW)
        with pytest.raises(StateConflict):
            store.check_account_identity("account-a", "fixture", "out/b")
    finally:
        store.close()


def test_account_run_status_and_pause_updates(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "data")
    try:
        _create_account(store)
        due = NOW + timedelta(hours=6)
        store.mark_account_attempt("account-a", NOW)
        store.record_account_run(
            "account-a",
            now=NOW + timedelta(seconds=10),
            scan_completed=True,
            next_due_at=due,
            health="healthy",
            error_category=None,
            cooldown_until=None,
            paused_reason=None,
        )
        record = store.get_account("account-a")
        assert record is not None
        assert record.last_attempt_at == NOW
        assert record.last_scan_at == NOW + timedelta(seconds=10)
        assert record.next_due_at == due
        assert record.health == "healthy"
        assert record.consecutive_failures == 0

        store.record_account_run(
            "account-a",
            now=NOW + timedelta(seconds=20),
            scan_completed=False,
            next_due_at=due,
            health="cooldown",
            error_category="rate_limited",
            cooldown_until=NOW + timedelta(seconds=200),
            paused_reason=None,
        )
        record = store.get_account("account-a")
        assert record is not None
        assert record.health == "cooldown"
        assert record.last_error_category == "rate_limited"
        assert record.consecutive_failures == 1
        assert record.last_scan_at == NOW + timedelta(seconds=10)

        store.record_test_success("account-a", NOW + timedelta(seconds=30))
        record = store.get_account("account-a")
        assert record is not None
        assert record.health == "healthy"
        assert record.cooldown_until is None
        assert record.last_error_category is None
    finally:
        store.close()


def test_document_lifecycle_and_alias_deduplication(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "data")
    try:
        document = _create_document(store)
        assert document.state == "discovered"
        same = store.get_document_by_identity("account-a", "fixture", "doc-1", None)
        assert same is not None and same.local_id == document.local_id

        store.mark_pending_delivery(
            document.local_id,
            digest="a" * 64,
            size_bytes=123,
            staged_name="doc-1-aaaa.staged",
            destination_relpath="output/account-a/invoice-abcd.pdf",
            attempts=1,
            now=NOW,
        )
        pending = store.get_document_by_local_id("account-a", document.local_id)
        assert pending is not None
        assert pending.state == "pending_delivery"
        assert pending.publication_started_at is None

        store.mark_publication_started(document.local_id, NOW)
        started = store.get_document_by_local_id("account-a", document.local_id)
        assert started is not None
        assert started.publication_started_at == NOW

        store.mark_handed_off(document.local_id, NOW)
        delivered = store.get_document_by_local_id("account-a", document.local_id)
        assert delivered is not None
        assert delivered.state == "handed_off"
        assert delivered.delivered_at == NOW

        alias = store.create_document(
            account_id="account-a",
            adapter_id="fixture",
            remote_id="doc-2",
            revision="r1",
            filename="alias.pdf",
            content_type="application/pdf",
            declared_size=123,
            now=NOW,
        )
        canonical = store.find_delivered_by_digest("account-a", "a" * 64, alias.local_id)
        assert canonical is not None and canonical.local_id == document.local_id
        store.mark_alias(
            alias.local_id,
            canonical_local_id=canonical.local_id,
            digest="a" * 64,
            size_bytes=123,
            now=NOW,
        )
        alias_record = store.get_document_by_local_id("account-a", alias.local_id)
        assert alias_record is not None
        assert alias_record.state == "duplicate_alias"
        assert alias_record.canonical_local_id == document.local_id
        assert store.document_counts("account-a") == {"handed_off": 1, "duplicate_alias": 1}
        assert store.referenced_staging_names("account-a") == set()
    finally:
        store.close()


def test_pending_and_uncertain_staging_references_are_preserved(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "data")
    try:
        document = _create_document(store)
        store.mark_pending_delivery(
            document.local_id,
            digest="b" * 64,
            size_bytes=10,
            staged_name="doc-1-staged.staged",
            destination_relpath="output/account-a/file.pdf",
            attempts=1,
            now=NOW,
        )
        assert store.referenced_staging_names("account-a") == {"doc-1-staged.staged"}
        store.mark_delivery_uncertain(
            document.local_id, error_category="delivery_uncertain", now=NOW
        )
        assert store.referenced_staging_names("account-a") == {"doc-1-staged.staged"}
        recovery = store.list_recovery_documents("account-a")
        assert [item.state for item in recovery] == ["delivery_uncertain"]
        assert store.recent_failure_categories("account-a") == ["delivery_uncertain"]
    finally:
        store.close()


def test_backup_is_consistent_private_and_never_overwrites(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    store = StateStore(data_dir)
    try:
        _create_document(store)
        destination = tmp_path / "backup" / "state.sqlite3"
        destination.parent.mkdir()
        store.backup(destination)
        assert destination.exists()
        assert destination.stat().st_mode & 0o777 == 0o600
        with pytest.raises(StateError, match="already exists"):
            store.backup(destination)
        backup_conn = sqlite3.connect(destination)
        try:
            count = backup_conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            assert count == 1
        finally:
            backup_conn.close()
        with pytest.raises(StateError, match="does not exist"):
            store.backup(tmp_path / "missing" / "state.sqlite3")
    finally:
        store.close()


def test_migration_v1_to_v2_preserves_account_timing_and_backs_up(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "state.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (1, 'v1')")
        conn.execute(
            """
            CREATE TABLE accounts (
                account_id TEXT PRIMARY KEY,
                adapter_id TEXT NOT NULL,
                output TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_attempt_at TEXT,
                last_scan_at TEXT,
                next_due_at TEXT,
                health TEXT NOT NULL DEFAULT 'unknown',
                paused_reason TEXT,
                cooldown_until TEXT,
                last_error_category TEXT,
                consecutive_failures INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE documents (
                local_id TEXT PRIMARY KEY
            )
            """
        )
        conn.execute(
            """
            INSERT INTO accounts(
                account_id, adapter_id, output, created_at, updated_at,
                last_attempt_at, last_scan_at, cooldown_until, health
            ) VALUES (
                'account-a', 'vrk', 'out/a', '2026-01-01T00:00:00+00:00',
                '2026-01-01T00:00:00+00:00', '2026-01-01T12:00:00+00:00',
                '2026-01-01T12:01:00+00:00', '2026-01-01T13:00:00+00:00', 'healthy'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    store = StateStore(data_dir)
    try:
        assert store._current_version() == SCHEMA_VERSION
        backups = list((data_dir / "backups").glob("pre-migration-v1-*.sqlite3"))
        assert len(backups) == 1
        record = store.get_account("account-a")
        assert record is not None
        assert record.output == "out/a"
        assert record.last_outcome is None
        gate = store.get_gate("vrk", "account-a")
        assert gate is not None
        assert gate.last_attempt_at == datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        assert gate.last_success_at == datetime(2026, 1, 1, 12, 1, tzinfo=UTC)
        assert gate.provider_cooldown_until == datetime(2026, 1, 1, 13, 0, tzinfo=UTC)
    finally:
        store.close()

# SPDX-License-Identifier: GPL-3.0-or-later
"""Versioned SQLite ledger, migrations and consistent backups."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .errors import StateConflict, StateError

SCHEMA_VERSION = 1

_MIGRATION_1: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL
    )
    """,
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
    """,
    """
    CREATE TABLE documents (
        local_id TEXT PRIMARY KEY,
        account_id TEXT NOT NULL,
        adapter_id TEXT NOT NULL,
        remote_id TEXT NOT NULL,
        revision TEXT,
        revision_key TEXT NOT NULL,
        filename TEXT NOT NULL,
        content_type TEXT,
        declared_size INTEGER,
        state TEXT NOT NULL,
        digest TEXT,
        size_bytes INTEGER,
        staged_name TEXT,
        destination_relpath TEXT,
        canonical_local_id TEXT,
        attempts INTEGER NOT NULL DEFAULT 0,
        error_category TEXT,
        discovered_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        staged_at TEXT,
        pending_at TEXT,
        publication_started_at TEXT,
        delivered_at TEXT,
        UNIQUE(account_id, adapter_id, remote_id, revision_key),
        FOREIGN KEY(account_id) REFERENCES accounts(account_id)
    )
    """,
    "CREATE INDEX idx_documents_account_digest ON documents(account_id, digest, state)",
    "CREATE INDEX idx_documents_account_state ON documents(account_id, state)",
)

_MIGRATIONS: dict[int, tuple[str, ...]] = {1: _MIGRATION_1}


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_iso(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise StateError("timestamp must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def from_iso(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise StateError("stored timestamp is invalid") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class AccountRecord:
    account_id: str
    adapter_id: str
    output: str
    created_at: datetime
    updated_at: datetime
    last_attempt_at: datetime | None
    last_scan_at: datetime | None
    next_due_at: datetime | None
    health: str
    paused_reason: str | None
    cooldown_until: datetime | None
    last_error_category: str | None
    consecutive_failures: int


@dataclass(frozen=True)
class DocumentRecord:
    local_id: str
    account_id: str
    adapter_id: str
    remote_id: str
    revision: str | None
    filename: str
    content_type: str | None
    declared_size: int | None
    state: str
    digest: str | None
    size_bytes: int | None
    staged_name: str | None
    destination_relpath: str | None
    canonical_local_id: str | None
    attempts: int
    error_category: str | None
    discovered_at: datetime
    updated_at: datetime
    staged_at: datetime | None
    pending_at: datetime | None
    publication_started_at: datetime | None
    delivered_at: datetime | None


class StateStore:
    """SQLite state store with explicit migrations and transactional updates."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.db_path = data_dir / "state.sqlite3"
        self.locks_dir = data_dir / "locks"
        self.sessions_dir = data_dir / "sessions"
        self.backups_dir = data_dir / "backups"
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.sessions_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self.backups_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        except OSError as exc:
            raise StateError("state directory is not accessible") from exc
        try:
            self._conn = sqlite3.connect(
                self.db_path,
                timeout=30.0,
                isolation_level=None,
                check_same_thread=False,
            )
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA busy_timeout = 5000")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")
            self._migrate()
        except sqlite3.Error as exc:
            raise StateError("state database could not be opened") from exc

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[None]:
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as exc:
            raise StateError("state transaction could not start") from exc
        try:
            yield
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("ROLLBACK")
            raise
        else:
            try:
                self._conn.execute("COMMIT")
            except sqlite3.Error as exc:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("ROLLBACK")
                raise StateError("state transaction could not commit") from exc

    def _current_version(self) -> int:
        tables = {
            str(row[0])
            for row in self._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if "schema_migrations" not in tables:
            return 0
        row = self._conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
        return int(row[0]) if row is not None and row[0] is not None else 0

    def _has_any_tables(self) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone()
        return row is not None

    def _backup_before_migration(self, current_version: int) -> Path:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        destination = self.backups_dir / f"pre-migration-v{current_version}-{stamp}.sqlite3"
        self._write_backup(destination)
        return destination

    def _write_backup(self, destination: Path) -> None:
        temp = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
        if destination.exists():
            raise StateError("backup destination already exists")
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            dest_conn = sqlite3.connect(temp)
            try:
                self._conn.backup(dest_conn)
                result = dest_conn.execute("PRAGMA integrity_check").fetchone()
                if result is None or str(result[0]).lower() != "ok":
                    raise StateError("backup integrity check failed")
            finally:
                dest_conn.close()
            os.chmod(temp, 0o600)
            try:
                os.link(temp, destination)
            except FileExistsError as exc:
                raise StateError("backup destination already exists") from exc
            finally:
                with contextlib.suppress(FileNotFoundError):
                    temp.unlink()
        except sqlite3.Error as exc:
            with contextlib.suppress(OSError):
                temp.unlink()
            raise StateError("state backup failed") from exc
        except BaseException:
            with contextlib.suppress(OSError):
                temp.unlink()
            raise

    def _migrate(self) -> None:
        current = self._current_version()
        if current > SCHEMA_VERSION:
            raise StateError("state database schema is newer than this application")
        if current == SCHEMA_VERSION:
            return
        has_tables = self._has_any_tables()
        if current > 0 or (has_tables and self.db_path.stat().st_size > 0):
            self._backup_before_migration(current)
        try:
            with self._transaction():
                current = self._current_version()
                if current > SCHEMA_VERSION:
                    raise StateError("state database schema is newer than this application")
                for version in range(current + 1, SCHEMA_VERSION + 1):
                    statements = _MIGRATIONS.get(version)
                    if statements is None:
                        raise StateError(f"missing migration for schema version {version}")
                    for statement in statements:
                        self._conn.execute(statement)
                    self._conn.execute(
                        "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                        (version, to_iso(utc_now())),
                    )
        except sqlite3.Error as exc:
            raise StateError("state database migration failed") from exc

    def backup(self, destination: Path) -> None:
        """Create a consistent SQLite snapshot without session files."""

        if not destination.parent.exists():
            raise StateError("backup destination directory does not exist")
        self._write_backup(destination)

    def ensure_account_identity(
        self,
        account_id: str,
        adapter_id: str,
        output: str,
        *,
        now: datetime | None = None,
    ) -> tuple[AccountRecord, bool]:
        timestamp = to_iso(now or utc_now())
        try:
            with self._transaction():
                row = self._conn.execute(
                    "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
                ).fetchone()
                if row is not None:
                    if row["adapter_id"] != adapter_id or row["output"] != output:
                        raise StateConflict(
                            f"account {account_id!r} is already bound to a different "
                            "adapter or output path"
                        )
                    self._conn.execute(
                        "UPDATE accounts SET updated_at = ? WHERE account_id = ?",
                        (timestamp, account_id),
                    )
                    refreshed = self._conn.execute(
                        "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
                    ).fetchone()
                    if refreshed is None:
                        raise StateError("account record disappeared")
                    return self._account_record(refreshed), False
                self._conn.execute(
                    """
                    INSERT INTO accounts(
                        account_id, adapter_id, output, created_at, updated_at, health
                    ) VALUES (?, ?, ?, ?, ?, 'unknown')
                    """,
                    (account_id, adapter_id, output, timestamp, timestamp),
                )
                created = self._conn.execute(
                    "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
                ).fetchone()
                if created is None:
                    raise StateError("account record could not be created")
                return self._account_record(created), True
        except sqlite3.Error as exc:
            raise StateError("account identity could not be stored") from exc

    def check_account_identity(self, account_id: str, adapter_id: str, output: str) -> None:
        row = self._conn.execute(
            "SELECT adapter_id, output FROM accounts WHERE account_id = ?", (account_id,)
        ).fetchone()
        if row is None:
            return
        if row["adapter_id"] != adapter_id or row["output"] != output:
            raise StateConflict(
                f"account {account_id!r} is already bound to a different adapter or output path"
            )

    def get_account(self, account_id: str) -> AccountRecord | None:
        row = self._conn.execute(
            "SELECT * FROM accounts WHERE account_id = ?", (account_id,)
        ).fetchone()
        return self._account_record(row) if row is not None else None

    def list_accounts(self) -> tuple[AccountRecord, ...]:
        rows = self._conn.execute("SELECT * FROM accounts ORDER BY account_id").fetchall()
        return tuple(self._account_record(row) for row in rows)

    @staticmethod
    def _account_record(row: sqlite3.Row) -> AccountRecord:
        return AccountRecord(
            account_id=str(row["account_id"]),
            adapter_id=str(row["adapter_id"]),
            output=str(row["output"]),
            created_at=from_iso(str(row["created_at"])) or utc_now(),
            updated_at=from_iso(str(row["updated_at"])) or utc_now(),
            last_attempt_at=from_iso(row["last_attempt_at"]),
            last_scan_at=from_iso(row["last_scan_at"]),
            next_due_at=from_iso(row["next_due_at"]),
            health=str(row["health"]),
            paused_reason=row["paused_reason"],
            cooldown_until=from_iso(row["cooldown_until"]),
            last_error_category=row["last_error_category"],
            consecutive_failures=int(row["consecutive_failures"]),
        )

    def mark_account_attempt(self, account_id: str, now: datetime) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    "UPDATE accounts SET last_attempt_at = ?, updated_at = ? WHERE account_id = ?",
                    (to_iso(now), to_iso(now), account_id),
                )
        except sqlite3.Error as exc:
            raise StateError("account attempt could not be recorded") from exc

    def record_account_run(
        self,
        account_id: str,
        *,
        now: datetime,
        scan_completed: bool,
        next_due_at: datetime | None,
        health: str,
        error_category: str | None,
        cooldown_until: datetime | None,
        paused_reason: str | None,
    ) -> None:
        try:
            with self._transaction():
                row = self._conn.execute(
                    "SELECT consecutive_failures FROM accounts WHERE account_id = ?",
                    (account_id,),
                ).fetchone()
                if row is None:
                    raise StateError("account record is missing")
                failures = 0 if scan_completed else int(row["consecutive_failures"]) + 1
                last_scan = to_iso(now) if scan_completed else None
                if scan_completed:
                    self._conn.execute(
                        """
                        UPDATE accounts
                        SET last_scan_at = ?, next_due_at = ?, health = ?, paused_reason = ?,
                            cooldown_until = ?, last_error_category = ?,
                            consecutive_failures = ?, updated_at = ?
                        WHERE account_id = ?
                        """,
                        (
                            last_scan,
                            to_iso(next_due_at) if next_due_at else None,
                            health,
                            paused_reason,
                            to_iso(cooldown_until) if cooldown_until else None,
                            error_category,
                            failures,
                            to_iso(now),
                            account_id,
                        ),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE accounts
                        SET next_due_at = ?, health = ?, paused_reason = ?, cooldown_until = ?,
                            last_error_category = ?, consecutive_failures = ?, updated_at = ?
                        WHERE account_id = ?
                        """,
                        (
                            to_iso(next_due_at) if next_due_at else None,
                            health,
                            paused_reason,
                            to_iso(cooldown_until) if cooldown_until else None,
                            error_category,
                            failures,
                            to_iso(now),
                            account_id,
                        ),
                    )
        except sqlite3.Error as exc:
            raise StateError("account run result could not be recorded") from exc

    def record_test_success(self, account_id: str, now: datetime) -> None:
        try:
            with self._transaction():
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) FROM documents
                    WHERE account_id = ?
                      AND state IN ('failed', 'blocked', 'delivery_uncertain')
                    """,
                    (account_id,),
                ).fetchone()
                unresolved = int(row[0]) if row is not None else 0
                health = "degraded" if unresolved > 0 else "healthy"
                self._conn.execute(
                    """
                    UPDATE accounts
                    SET health = ?, paused_reason = NULL, cooldown_until = NULL,
                        last_error_category = NULL, updated_at = ?
                    WHERE account_id = ?
                    """,
                    (health, to_iso(now), account_id),
                )
        except sqlite3.Error as exc:
            raise StateError("account test result could not be recorded") from exc

    def record_test_failure(
        self,
        account_id: str,
        *,
        now: datetime,
        health: str,
        error_category: str,
        paused_reason: str | None,
        cooldown_until: datetime | None = None,
    ) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    UPDATE accounts
                    SET health = ?, last_error_category = ?, paused_reason = ?,
                        cooldown_until = ?, updated_at = ?
                    WHERE account_id = ?
                    """,
                    (
                        health,
                        error_category,
                        paused_reason,
                        to_iso(cooldown_until) if cooldown_until else None,
                        to_iso(now),
                        account_id,
                    ),
                )
        except sqlite3.Error as exc:
            raise StateError("account test result could not be recorded") from exc

    @staticmethod
    def _document_record(row: sqlite3.Row) -> DocumentRecord:
        return DocumentRecord(
            local_id=str(row["local_id"]),
            account_id=str(row["account_id"]),
            adapter_id=str(row["adapter_id"]),
            remote_id=str(row["remote_id"]),
            revision=row["revision"],
            filename=str(row["filename"]),
            content_type=row["content_type"],
            declared_size=int(row["declared_size"]) if row["declared_size"] is not None else None,
            state=str(row["state"]),
            digest=row["digest"],
            size_bytes=int(row["size_bytes"]) if row["size_bytes"] is not None else None,
            staged_name=row["staged_name"],
            destination_relpath=row["destination_relpath"],
            canonical_local_id=row["canonical_local_id"],
            attempts=int(row["attempts"]),
            error_category=row["error_category"],
            discovered_at=from_iso(str(row["discovered_at"])) or utc_now(),
            updated_at=from_iso(str(row["updated_at"])) or utc_now(),
            staged_at=from_iso(row["staged_at"]),
            pending_at=from_iso(row["pending_at"]),
            publication_started_at=from_iso(row["publication_started_at"]),
            delivered_at=from_iso(row["delivered_at"]),
        )

    def get_document_by_identity(
        self,
        account_id: str,
        adapter_id: str,
        remote_id: str,
        revision: str | None,
    ) -> DocumentRecord | None:
        row = self._conn.execute(
            """
            SELECT * FROM documents
            WHERE account_id = ? AND adapter_id = ? AND remote_id = ? AND revision_key = ?
            """,
            (account_id, adapter_id, remote_id, revision or ""),
        ).fetchone()
        return self._document_record(row) if row is not None else None

    def get_document_by_local_id(self, account_id: str, local_id: str) -> DocumentRecord | None:
        row = self._conn.execute(
            "SELECT * FROM documents WHERE account_id = ? AND local_id = ?",
            (account_id, local_id),
        ).fetchone()
        return self._document_record(row) if row is not None else None

    def create_document(
        self,
        *,
        account_id: str,
        adapter_id: str,
        remote_id: str,
        revision: str | None,
        filename: str,
        content_type: str | None,
        declared_size: int | None,
        now: datetime,
    ) -> DocumentRecord:
        local_id = f"doc_{uuid.uuid4().hex}"
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    INSERT INTO documents(
                        local_id, account_id, adapter_id, remote_id, revision, revision_key,
                        filename, content_type, declared_size, state, attempts,
                        discovered_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered', 0, ?, ?)
                    """,
                    (
                        local_id,
                        account_id,
                        adapter_id,
                        remote_id,
                        revision,
                        revision or "",
                        filename,
                        content_type,
                        declared_size,
                        to_iso(now),
                        to_iso(now),
                    ),
                )
        except sqlite3.Error as exc:
            raise StateError("document record could not be created") from exc
        record = self.get_document_by_local_id(account_id, local_id)
        if record is None:
            raise StateError("document record disappeared")
        return record

    def refresh_document_metadata(
        self,
        local_id: str,
        *,
        filename: str,
        content_type: str | None,
        declared_size: int | None,
        now: datetime,
    ) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    UPDATE documents
                    SET filename = ?, content_type = ?, declared_size = ?, updated_at = ?
                    WHERE local_id = ?
                    """,
                    (filename, content_type, declared_size, to_iso(now), local_id),
                )
        except sqlite3.Error as exc:
            raise StateError("document metadata could not be refreshed") from exc

    def find_delivered_by_digest(
        self, account_id: str, digest: str, exclude_local_id: str
    ) -> DocumentRecord | None:
        row = self._conn.execute(
            """
            SELECT * FROM documents
            WHERE account_id = ? AND digest = ? AND state = 'handed_off' AND local_id != ?
            ORDER BY delivered_at LIMIT 1
            """,
            (account_id, digest, exclude_local_id),
        ).fetchone()
        return self._document_record(row) if row is not None else None

    def mark_pending_delivery(
        self,
        local_id: str,
        *,
        digest: str,
        size_bytes: int,
        staged_name: str,
        destination_relpath: str,
        attempts: int,
        now: datetime,
    ) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    UPDATE documents
                    SET state = 'pending_delivery', digest = ?, size_bytes = ?,
                        staged_name = ?, destination_relpath = ?, canonical_local_id = NULL,
                        attempts = ?, error_category = NULL, staged_at = ?, pending_at = ?,
                        publication_started_at = NULL, delivered_at = NULL, updated_at = ?
                    WHERE local_id = ?
                    """,
                    (
                        digest,
                        size_bytes,
                        staged_name,
                        destination_relpath,
                        attempts,
                        to_iso(now),
                        to_iso(now),
                        to_iso(now),
                        local_id,
                    ),
                )
        except sqlite3.Error as exc:
            raise StateError("pending delivery could not be recorded") from exc

    def mark_publication_started(self, local_id: str, now: datetime) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    UPDATE documents
                    SET publication_started_at = ?, updated_at = ?
                    WHERE local_id = ? AND state = 'pending_delivery'
                    """,
                    (to_iso(now), to_iso(now), local_id),
                )
        except sqlite3.Error as exc:
            raise StateError("publication start could not be recorded") from exc

    def mark_handed_off(self, local_id: str, now: datetime) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    UPDATE documents
                    SET state = 'handed_off', error_category = NULL, staged_name = NULL,
                        delivered_at = ?, updated_at = ?
                    WHERE local_id = ?
                    """,
                    (to_iso(now), to_iso(now), local_id),
                )
        except sqlite3.Error as exc:
            raise StateError("handoff could not be recorded") from exc

    def mark_alias(
        self,
        local_id: str,
        *,
        canonical_local_id: str,
        digest: str,
        size_bytes: int,
        now: datetime,
    ) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    UPDATE documents
                    SET state = 'duplicate_alias', digest = ?, size_bytes = ?,
                        canonical_local_id = ?, error_category = NULL, staged_name = NULL,
                        updated_at = ?
                    WHERE local_id = ?
                    """,
                    (digest, size_bytes, canonical_local_id, to_iso(now), local_id),
                )
        except sqlite3.Error as exc:
            raise StateError("duplicate alias could not be recorded") from exc

    def mark_blocked(self, local_id: str, *, error_category: str, now: datetime) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    UPDATE documents
                    SET state = 'blocked', error_category = ?, staged_name = NULL, updated_at = ?
                    WHERE local_id = ?
                    """,
                    (error_category, to_iso(now), local_id),
                )
        except sqlite3.Error as exc:
            raise StateError("blocked document could not be recorded") from exc

    def mark_failed(
        self,
        local_id: str,
        *,
        error_category: str,
        attempts: int,
        now: datetime,
    ) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    UPDATE documents
                    SET state = 'failed', error_category = ?, attempts = ?, digest = NULL,
                        size_bytes = NULL, staged_name = NULL, destination_relpath = NULL,
                        publication_started_at = NULL, updated_at = ?
                    WHERE local_id = ?
                    """,
                    (error_category, attempts, to_iso(now), local_id),
                )
        except sqlite3.Error as exc:
            raise StateError("document failure could not be recorded") from exc

    def mark_delivery_uncertain(self, local_id: str, *, error_category: str, now: datetime) -> None:
        try:
            with self._transaction():
                self._conn.execute(
                    """
                    UPDATE documents
                    SET state = 'delivery_uncertain', error_category = ?, updated_at = ?
                    WHERE local_id = ?
                    """,
                    (error_category, to_iso(now), local_id),
                )
        except sqlite3.Error as exc:
            raise StateError("uncertain delivery could not be recorded") from exc

    def list_recovery_documents(self, account_id: str) -> tuple[DocumentRecord, ...]:
        rows = self._conn.execute(
            """
            SELECT * FROM documents
            WHERE account_id = ? AND state IN ('pending_delivery', 'delivery_uncertain')
            ORDER BY local_id
            """,
            (account_id,),
        ).fetchall()
        return tuple(self._document_record(row) for row in rows)

    def referenced_staging_names(self, account_id: str) -> set[str]:
        rows = self._conn.execute(
            """
            SELECT staged_name FROM documents
            WHERE account_id = ?
              AND staged_name IS NOT NULL
              AND state IN ('pending_delivery', 'delivery_uncertain')
            """,
            (account_id,),
        ).fetchall()
        return {str(row[0]) for row in rows if row[0] is not None}

    def document_counts(self, account_id: str) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT state, COUNT(*) AS count FROM documents WHERE account_id = ? GROUP BY state",
            (account_id,),
        ).fetchall()
        return {str(row["state"]): int(row["count"]) for row in rows}

    def recent_failure_categories(self, account_id: str, limit: int = 5) -> list[str]:
        rows = self._conn.execute(
            """
            SELECT DISTINCT error_category FROM documents
            WHERE account_id = ? AND state IN ('failed', 'blocked', 'delivery_uncertain')
              AND error_category IS NOT NULL
            ORDER BY error_category LIMIT ?
            """,
            (account_id, limit),
        ).fetchall()
        return [str(row[0]) for row in rows]

    def _rows(self, query: str, parameters: Sequence[object] = ()) -> list[sqlite3.Row]:
        return self._conn.execute(query, parameters).fetchall()

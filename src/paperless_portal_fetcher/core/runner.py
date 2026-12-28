# SPDX-License-Identifier: GPL-3.0-or-later
"""Account scan orchestration, recovery, document processing and retries."""

from __future__ import annotations

import asyncio
import inspect
import os
import random
import stat
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

from ..adapters.base import BaseAdapter
from .config import AccountConfig, AppConfig
from .delivery import DeliveryManager, StagedPart
from .errors import (
    AccountLocked,
    AuthenticationFailed,
    DestinationConflict,
    DocumentBlocked,
    DocumentUnavailable,
    FetcherError,
    InternalError,
    InvalidConfiguration,
    InvalidDocument,
    ProviderChanged,
    RateLimited,
    ReauthenticationRequired,
    StateConflict,
    StateError,
    StorageError,
    TransientProviderError,
)
from .locking import account_lock
from .logging import SafeLogger, get_logger
from .models import (
    AdapterContext,
    AdapterDescriptor,
    EnrollmentInteraction,
    ListingIssue,
    PortalDocument,
    TimeoutPolicy,
)
from .pdf import validate_pdf
from .registry import AdapterRegistry
from .state import DocumentRecord, StateStore, to_iso

_SLEEP = Callable[[float], Awaitable[None]]
_RANDOM = Callable[[], float]


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class AccountRunSummary:
    account_id: str
    status: str
    ok: bool
    health: str
    listed: int = 0
    handed_off: int = 0
    reconciled: int = 0
    recovered: int = 0
    duplicates: int = 0
    skipped: int = 0
    failed: int = 0
    blocked: int = 0
    uncertain: int = 0
    error_category: str | None = None
    next_due_at: datetime | None = None
    skip_reason: str | None = None
    next_eligible_at: datetime | None = None
    incomplete_sources: tuple[dict[str, object], ...] = ()

    def public_dict(self) -> dict[str, object]:
        return {
            "account_id": self.account_id,
            "status": self.status,
            "outcome": self.status,
            "ok": self.ok,
            "health": self.health,
            "listed": self.listed,
            "handed_off": self.handed_off,
            "reconciled": self.reconciled,
            "recovered": self.recovered,
            "duplicates": self.duplicates,
            "skipped": self.skipped,
            "failed": self.failed,
            "blocked": self.blocked,
            "uncertain": self.uncertain,
            "error_category": self.error_category,
            "next_due_at": to_iso(self.next_due_at) if self.next_due_at else None,
            "skip_reason": self.skip_reason,
            "next_eligible_at": to_iso(self.next_eligible_at) if self.next_eligible_at else None,
            "incomplete_sources": [dict(item) for item in self.incomplete_sources],
        }


@dataclass(frozen=True)
class TestAccountSummary:
    account_id: str
    status: str
    ok: bool
    listed: int = 0
    error_category: str | None = None
    skip_reason: str | None = None
    next_eligible_at: datetime | None = None
    incomplete_sources: tuple[dict[str, object], ...] = ()

    def public_dict(self) -> dict[str, object]:
        return {
            "account_id": self.account_id,
            "status": self.status,
            "outcome": self.status,
            "ok": self.ok,
            "listed": self.listed,
            "error_category": self.error_category,
            "skip_reason": self.skip_reason,
            "next_eligible_at": to_iso(self.next_eligible_at) if self.next_eligible_at else None,
            "incomplete_sources": [dict(item) for item in self.incomplete_sources],
        }


@dataclass(frozen=True)
class AuthEnrollmentSummary:
    account_id: str
    status: str
    ok: bool
    error_category: str | None = None
    skip_reason: str | None = None
    next_eligible_at: datetime | None = None

    def public_dict(self) -> dict[str, object]:
        return {
            "account_id": self.account_id,
            "status": self.status,
            "outcome": self.status,
            "ok": self.ok,
            "error_category": self.error_category,
            "skip_reason": self.skip_reason,
            "next_eligible_at": to_iso(self.next_eligible_at) if self.next_eligible_at else None,
        }


@dataclass(frozen=True)
class RetryDocumentSummary:
    account_id: str
    local_id: str
    status: str
    ok: bool
    outcome: str
    error_category: str | None = None

    def public_dict(self) -> dict[str, object]:
        return {
            "account_id": self.account_id,
            "local_id": self.local_id,
            "status": self.status,
            "outcome": self.outcome,
            "ok": self.ok,
            "error_category": self.error_category,
        }


@dataclass
class _RunCounts:
    listed: int = 0
    handed_off: int = 0
    reconciled: int = 0
    recovered: int = 0
    duplicates: int = 0
    skipped: int = 0
    failed: int = 0
    blocked: int = 0
    uncertain: int = 0


class Runner:
    """Coordinates isolated account runs against the state and delivery boundaries."""

    def __init__(
        self,
        *,
        config: AppConfig,
        registry: AdapterRegistry,
        store: StateStore,
        delivery: DeliveryManager,
        logger: SafeLogger | None = None,
        now_fn: Callable[[], datetime] = _utc_now,
        sleep: _SLEEP = asyncio.sleep,
        random_fn: _RANDOM = random.random,
        retry_base_seconds: float = 5.0,
        retry_max_seconds: float = 300.0,
    ) -> None:
        self.config = config
        self.registry = registry
        self.store = store
        self.delivery = delivery
        self.logger = logger or get_logger("runner")
        self._now = now_fn
        self._sleep = sleep
        self._random = random_fn
        self._retry_base_seconds = retry_base_seconds
        self._retry_max_seconds = retry_max_seconds

    def _retry_delay(self, attempt: int) -> float:
        raw = self._retry_base_seconds * (2 ** max(0, attempt - 1))
        bounded = min(raw, self._retry_max_seconds)
        jitter = 0.5 + (float(self._random()) * 0.5)
        delay = min(float(self._retry_max_seconds), max(0.0, float(bounded) * jitter))
        return float(delay)

    @staticmethod
    def _cooldown_until(retry_after: float | None, now: datetime) -> datetime:
        seconds = 60.0 if retry_after is None else retry_after
        bounded = max(1.0, min(float(seconds), 86_400.0))
        return now + timedelta(seconds=bounded)

    def _session_dir(self, account_id: str) -> Path:
        path = self.store.sessions_dir / account_id
        try:
            lstat = path.lstat()
        except FileNotFoundError:
            try:
                path.mkdir(mode=0o700)
            except FileExistsError:
                pass
            except OSError as exc:
                raise StateError("account session directory could not be created") from exc
            lstat = path.lstat()
        except OSError as exc:
            raise StateError("account session directory is not accessible") from exc
        if stat.S_ISLNK(lstat.st_mode) or not stat.S_ISDIR(lstat.st_mode):
            raise StateError("account session path must be a private directory")
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            raise StateError("account session directory permissions could not be secured") from exc
        return path

    def _build_context(
        self, account: AccountConfig, adapter_id: str
    ) -> tuple[AdapterContext, AdapterDescriptor]:
        descriptor = self.registry.descriptor(account.adapter)
        context = AdapterContext(
            account_id=account.id,
            adapter_id=adapter_id,
            settings=account.settings,
            secrets=account.resolved_secrets,
            session_dir=self._session_dir(account.id),
            logger=self.logger.bind(account_id=account.id, adapter_id=adapter_id),
            timeouts=TimeoutPolicy(
                request_timeout_seconds=account.request_timeout_seconds,
                max_document_bytes=account.max_document_bytes,
                max_attempts=account.max_attempts,
            ),
        )
        return context, descriptor

    @staticmethod
    def _validate_portal_document(document: object) -> PortalDocument:
        if not isinstance(document, PortalDocument):
            raise ProviderChanged("adapter emitted an invalid document descriptor")
        if (
            not isinstance(document.remote_id, str)
            or not document.remote_id
            or len(document.remote_id) > 512
            or any(ord(char) < 32 for char in document.remote_id)
        ):
            raise ProviderChanged("adapter emitted an invalid remote identifier")
        if (
            not isinstance(document.filename, str)
            or not document.filename
            or len(document.filename) > 1024
        ):
            raise ProviderChanged("adapter emitted an invalid document filename")
        if document.revision is not None and (
            not isinstance(document.revision, str)
            or not document.revision
            or len(document.revision) > 255
            or any(ord(char) < 32 for char in document.revision)
        ):
            raise ProviderChanged("adapter emitted an invalid document revision")
        if document.content_type is not None and (
            not isinstance(document.content_type, str) or not document.content_type
        ):
            raise ProviderChanged("adapter emitted an invalid content type")
        if document.created_at is not None and (
            not isinstance(document.created_at, datetime)
            or document.created_at.tzinfo is None
            or document.created_at.utcoffset() is None
        ):
            raise ProviderChanged("adapter emitted a non-timezone-aware date")
        if document.size_bytes is not None and (
            not isinstance(document.size_bytes, int)
            or isinstance(document.size_bytes, bool)
            or document.size_bytes < 0
        ):
            raise ProviderChanged("adapter emitted an invalid document size")
        return document

    @staticmethod
    async def _close_async_iterator(iterator: AsyncIterator[object]) -> None:
        close_method = getattr(iterator, "aclose", None)
        if callable(close_method):
            close = cast(Callable[[], Awaitable[object]], close_method)
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                return

    async def _collect_documents(
        self, adapter: BaseAdapter, timeout_seconds: int
    ) -> list[PortalDocument]:
        documents: list[PortalDocument] = []
        seen_ids: set[str] = set()
        iterator = adapter.list_documents()
        try:
            try:
                async with asyncio.timeout(timeout_seconds):
                    async for raw_document in iterator:
                        document = self._validate_portal_document(raw_document)
                        if document.remote_id in seen_ids:
                            raise ProviderChanged("adapter emitted a duplicate remote identifier")
                        seen_ids.add(document.remote_id)
                        documents.append(document)
            except TimeoutError as exc:
                raise TransientProviderError("provider listing timed out") from exc
        finally:
            await self._close_async_iterator(cast(AsyncIterator[object], iterator))
        return documents

    async def _authenticate_and_list(
        self, account: AccountConfig, adapter: BaseAdapter
    ) -> list[PortalDocument]:
        last_transient: TransientProviderError | None = None
        for attempt in range(1, account.max_attempts + 1):
            try:
                try:
                    async with asyncio.timeout(account.request_timeout_seconds):
                        await adapter.authenticate()
                except TimeoutError as exc:
                    raise TransientProviderError("provider authentication timed out") from exc
                return await self._collect_documents(adapter, account.request_timeout_seconds)
            except TransientProviderError as exc:
                last_transient = exc
                if attempt >= account.max_attempts:
                    raise
                delay = self._retry_delay(attempt)
                self.logger.bind(account_id=account.id, adapter_id=account.adapter).warning(
                    "account_retry_scheduled",
                    operation="authenticate_list",
                    attempt=attempt,
                    error_category=exc.category,
                    delay_seconds=round(delay, 3),
                )
                await self._sleep(delay)
        if last_transient is not None:
            raise last_transient
        raise InternalError("provider operation failed")

    async def _stage_document(
        self,
        account: AccountConfig,
        adapter: BaseAdapter,
        local_id: str,
        document: PortalDocument,
    ) -> StagedPart:
        iterator = adapter.download_document(document)
        try:
            try:
                async with asyncio.timeout(account.request_timeout_seconds):
                    return await self.delivery.stage_stream(
                        account.id,
                        local_id,
                        iterator,
                        max_bytes=account.max_document_bytes,
                    )
            except TimeoutError as exc:
                raise TransientProviderError("document download timed out") from exc
        finally:
            await self._close_async_iterator(cast(AsyncIterator[object], iterator))

    def _recover_account(self, account: AccountConfig, counts: _RunCounts, now: datetime) -> None:
        records = self.store.list_recovery_documents(account.id)
        for record in records:
            if (
                record.destination_relpath is None
                or record.digest is None
                or record.size_bytes is None
                or record.staged_name is None
            ):
                self.store.mark_delivery_uncertain(
                    record.local_id, error_category="state_incomplete", now=now
                )
                counts.uncertain += 1
                continue
            try:
                snapshot = self.delivery.inspect_destination(record.destination_relpath)
            except DestinationConflict:
                self.store.mark_delivery_uncertain(
                    record.local_id, error_category="destination_conflict", now=now
                )
                counts.uncertain += 1
                continue
            except StorageError as exc:
                self.store.mark_delivery_uncertain(
                    record.local_id, error_category=exc.category, now=now
                )
                counts.uncertain += 1
                continue

            if snapshot.exists:
                if snapshot.digest == record.digest and snapshot.size_bytes == record.size_bytes:
                    self.store.mark_handed_off(record.local_id, now=now)
                    self.delivery.remove_staged(account.id, record.staged_name)
                    counts.reconciled += 1
                else:
                    self.store.mark_delivery_uncertain(
                        record.local_id, error_category="destination_conflict", now=now
                    )
                    counts.uncertain += 1
                continue

            if record.state == "delivery_uncertain":
                counts.uncertain += 1
                continue

            if record.publication_started_at is not None:
                self.store.mark_delivery_uncertain(
                    record.local_id, error_category="delivery_uncertain", now=now
                )
                counts.uncertain += 1
                continue

            try:
                staged_info = self.delivery.staged_info(account.id, record.staged_name)
            except StorageError:
                staged_info = None
            if staged_info is None:
                self.store.mark_delivery_uncertain(
                    record.local_id, error_category="staged_missing", now=now
                )
                counts.uncertain += 1
                continue
            if staged_info != (record.size_bytes, record.digest):
                self.store.mark_delivery_uncertain(
                    record.local_id, error_category="staged_corrupt", now=now
                )
                counts.uncertain += 1
                continue
            try:
                validate_pdf(
                    self.delivery.staged_path_for(account.id, record.staged_name),
                    size_bytes=record.size_bytes,
                )
            except FetcherError:
                self.store.mark_delivery_uncertain(
                    record.local_id, error_category="staged_corrupt", now=now
                )
                counts.uncertain += 1
                continue

            self.store.mark_publication_started(record.local_id, now)
            try:
                result = self.delivery.publish_staged(
                    account.id,
                    record.staged_name,
                    record.destination_relpath,
                    expected_digest=record.digest,
                    expected_size=record.size_bytes,
                )
            except DestinationConflict:
                self.store.mark_delivery_uncertain(
                    record.local_id, error_category="destination_conflict", now=now
                )
                counts.uncertain += 1
                continue
            except StorageError as exc:
                self.store.mark_delivery_uncertain(
                    record.local_id, error_category=exc.category, now=now
                )
                counts.uncertain += 1
                continue
            self.store.mark_handed_off(record.local_id, now=now)
            self.delivery.remove_staged(account.id, record.staged_name)
            if result.status == "published":
                counts.recovered += 1
            else:
                counts.reconciled += 1

    @staticmethod
    def _safe_source_label(value: str, fallback: str) -> str:
        cleaned = "".join(char for char in value.lower() if char.isalnum() or char in "_-")[:64]
        return cleaned or fallback

    def _sanitize_listing_issues(
        self, issues: tuple[ListingIssue, ...]
    ) -> tuple[dict[str, object], ...]:
        sanitized: list[dict[str, object]] = []
        for issue in issues:
            source = self._safe_source_label(str(issue.source), "unknown")
            reason = self._safe_source_label(str(issue.reason), "incomplete")
            count = int(issue.count) if isinstance(issue.count, int) and issue.count > 0 else 1
            sanitized.append({"source": source, "reason": reason, "count": count})
        return tuple(sanitized)

    @staticmethod
    def _required_interval(account: AccountConfig, *, manual: bool) -> int | None:
        minimum = account.adapter_minimum_interval_seconds
        if minimum is None:
            return None
        if manual:
            return minimum
        return account.scheduled_interval_seconds

    async def _run_account_async(
        self,
        account: AccountConfig,
        now_start: datetime,
        *,
        force: bool = False,
    ) -> AccountRunSummary:
        original = self.store.get_account(account.id)
        existing_pause = original.paused_reason if original is not None else None
        counts = _RunCounts()
        account_error: FetcherError | None = None
        account_error_category: str | None = None
        paused_reason: str | None = None
        cooldown_until: datetime | None = None
        health = "unknown"
        outcome = "failed"
        listing_succeeded = False
        incomplete_sources: tuple[dict[str, object], ...] = ()

        self.store.mark_account_attempt(account.id, now_start)
        self.logger.bind(account_id=account.id, adapter_id=account.adapter).info(
            "account_run_started",
            operation="scan",
            forced=force,
        )

        try:
            self.delivery.validate_layout()
            self._recover_account(account, counts, now_start)
            self.delivery.cleanup_unreferenced(
                account.id, self.store.referenced_staging_names(account.id)
            )
        except FetcherError as exc:
            account_error = exc
            account_error_category = exc.category
        except Exception:
            account_error = InternalError("preparation failed")
            account_error_category = "internal_error"

        adapter: BaseAdapter | None = None
        if account_error is None:
            try:
                context, descriptor = self._build_context(account, account.adapter)
                adapter = self.registry.create(account.adapter, context)
                documents = await self._authenticate_and_list(account, adapter)
                listing_succeeded = True
                incomplete_sources = self._sanitize_listing_issues(adapter.listing_issues())
                counts.listed = len(documents)
                for document in documents:
                    await self._process_document_async(
                        account, adapter, descriptor, document, counts
                    )
            except FetcherError as exc:
                account_error = exc
                account_error_category = exc.category
            except Exception:
                account_error = InternalError("account run failed")
                account_error_category = "internal_error"
            finally:
                if adapter is not None:
                    try:
                        await adapter.close()
                    except Exception:
                        self.logger.bind(account_id=account.id, adapter_id=account.adapter).warning(
                            "adapter_close_failed",
                            operation="close",
                            error_category="internal_error",
                        )

        now_end = self._now()
        assert original is not None

        if account_error is not None:
            paused_reason = existing_pause
            if isinstance(account_error, ReauthenticationRequired):
                health = "reauth_required"
                outcome = "blocked"
                paused_reason = "reauthentication_required"
            elif isinstance(account_error, AuthenticationFailed):
                health = "authentication_failed"
                outcome = "failed"
            elif isinstance(account_error, RateLimited):
                health = "cooldown"
                outcome = "failed"
                cooldown_until = self._cooldown_until(account_error.retry_after_seconds, now_end)
            elif isinstance(account_error, (ProviderChanged, TransientProviderError)):
                health = "degraded"
                outcome = "failed"
            else:
                health = "error"
                outcome = "failed"
            account_error_category = account_error.category
            if cooldown_until is not None:
                self.store.set_gate_cooldown(account.adapter, account.id, cooldown_until, now_end)
        else:
            has_doc_failure = any(
                value > 0
                for value in (
                    counts.failed,
                    counts.blocked,
                    counts.uncertain,
                )
            ) or bool(incomplete_sources)
            health = "degraded" if has_doc_failure else "healthy"
            outcome = "partial" if has_doc_failure else "completed"
            paused_reason = None

        scan_completed = account_error is None and listing_succeeded
        next_due_at: datetime | None
        if outcome == "blocked":
            next_due_at = None
        else:
            next_due_at = now_start + timedelta(seconds=account.scheduled_interval_seconds)
            if cooldown_until is not None and cooldown_until > next_due_at:
                next_due_at = cooldown_until

        if outcome == "completed":
            self.store.mark_gate_success(account.adapter, account.id, now_end)

        self.store.record_account_run(
            account.id,
            now=now_end,
            scan_completed=scan_completed,
            next_due_at=next_due_at,
            health=health,
            error_category=account_error_category,
            cooldown_until=cooldown_until,
            paused_reason=paused_reason,
            outcome=outcome,
            skip_reason=None,
            incomplete_sources=incomplete_sources if outcome == "partial" else (),
        )
        ok = outcome == "completed"
        summary = AccountRunSummary(
            account_id=account.id,
            status=outcome,
            ok=ok,
            health=health,
            listed=counts.listed,
            handed_off=counts.handed_off,
            reconciled=counts.reconciled,
            recovered=counts.recovered,
            duplicates=counts.duplicates,
            skipped=counts.skipped,
            failed=counts.failed,
            blocked=counts.blocked,
            uncertain=counts.uncertain,
            error_category=account_error_category,
            next_due_at=next_due_at,
            skip_reason=None,
            next_eligible_at=None,
            incomplete_sources=incomplete_sources if outcome == "partial" else (),
        )
        self.logger.bind(account_id=account.id, adapter_id=account.adapter).info(
            "account_run_completed",
            operation="scan",
            status=outcome,
            health=health,
            elapsed_seconds=round((now_end - now_start).total_seconds(), 3),
            listed=counts.listed,
            handed_off=counts.handed_off,
            reconciled=counts.reconciled,
            recovered=counts.recovered,
            duplicates=counts.duplicates,
            skipped=counts.skipped,
            failed=counts.failed,
            blocked=counts.blocked,
            uncertain=counts.uncertain,
            incomplete_sources=len(incomplete_sources),
            error_category=account_error_category,
        )
        return summary

    def _publish_staged_document(
        self,
        account: AccountConfig,
        record: DocumentRecord,
        *,
        digest: str,
        size_bytes: int,
        staged_name: str,
        destination_relpath: str,
        total_attempts: int,
        counts: _RunCounts,
    ) -> None:
        self.store.mark_pending_delivery(
            record.local_id,
            digest=digest,
            size_bytes=size_bytes,
            staged_name=staged_name,
            destination_relpath=destination_relpath,
            attempts=total_attempts,
            now=self._now(),
        )
        self.store.mark_publication_started(record.local_id, self._now())
        try:
            result = self.delivery.publish_staged(
                account.id,
                staged_name,
                destination_relpath,
                expected_digest=digest,
                expected_size=size_bytes,
            )
        except DestinationConflict:
            self.store.mark_delivery_uncertain(
                record.local_id,
                error_category="destination_conflict",
                now=self._now(),
            )
            counts.uncertain += 1
            return
        except StorageError as exc:
            try:
                snapshot = self.delivery.inspect_destination(destination_relpath)
            except StorageError:
                snapshot = None
            if (
                snapshot is not None
                and snapshot.exists
                and snapshot.digest == digest
                and snapshot.size_bytes == size_bytes
            ):
                self.store.mark_handed_off(record.local_id, now=self._now())
                self.delivery.remove_staged(account.id, staged_name)
                counts.reconciled += 1
                return
            self.store.mark_delivery_uncertain(
                record.local_id,
                error_category=exc.category,
                now=self._now(),
            )
            counts.uncertain += 1
            raise
        self.store.mark_handed_off(record.local_id, now=self._now())
        self.delivery.remove_staged(account.id, staged_name)
        if result.status == "published":
            counts.handed_off += 1
        else:
            counts.reconciled += 1

    async def _process_document_async(
        self,
        account: AccountConfig,
        adapter: BaseAdapter,
        descriptor: AdapterDescriptor,
        document: PortalDocument,
        counts: _RunCounts,
    ) -> None:
        """Async document processing with bounded transient download retries."""

        now = self._now()
        record = self.store.get_document_by_identity(
            account.id, account.adapter, document.remote_id, document.revision
        )
        if record is None:
            record = self.store.create_document(
                account_id=account.id,
                adapter_id=account.adapter,
                remote_id=document.remote_id,
                revision=document.revision,
                filename=self.delivery.sanitize_filename(document.filename),
                content_type=document.content_type,
                declared_size=document.size_bytes,
                now=now,
            )
        else:
            if record.state in {"handed_off", "duplicate_alias", "blocked"}:
                counts.skipped += 1
                return
            if record.state in {"pending_delivery", "delivery_uncertain"}:
                # Recovery already accounted for unresolved pending/uncertain records.
                return
            self.store.refresh_document_metadata(
                record.local_id,
                filename=self.delivery.sanitize_filename(document.filename),
                content_type=document.content_type,
                declared_size=document.size_bytes,
                now=now,
            )

        if document.content_type is not None and (
            document.content_type not in descriptor.supported_content_types
        ):
            self.store.mark_failed(
                record.local_id,
                error_category="invalid_document",
                attempts=record.attempts + 1,
                now=now,
            )
            counts.failed += 1
            return

        attempts_before = record.attempts
        for attempt in range(1, account.max_attempts + 1):
            total_attempts = attempts_before + attempt
            part: StagedPart | None = None
            try:
                part = await self._stage_document(account, adapter, record.local_id, document)
                if document.size_bytes is not None and part.size_bytes != document.size_bytes:
                    raise InvalidDocument("document size does not match announced size")
                validate_pdf(part.path, size_bytes=part.size_bytes)
                canonical = self.store.find_delivered_by_digest(
                    account.id, part.digest, record.local_id
                )
                if canonical is not None:
                    self.delivery.discard_part(part)
                    self.store.mark_alias(
                        record.local_id,
                        canonical_local_id=canonical.local_id,
                        digest=part.digest,
                        size_bytes=part.size_bytes,
                        now=self._now(),
                    )
                    counts.duplicates += 1
                    return

                try:
                    staged_name = self.delivery.promote_staged_part(account.id, part)
                except BaseException:
                    self.delivery.discard_part(part)
                    raise
                digest = part.digest
                size_bytes = part.size_bytes
                part = None
                destination_relpath = (
                    f"{account.output}/"
                    f"{
                        self.delivery.output_filename(
                            document.filename,
                            account_id=account.id,
                            adapter_id=account.adapter,
                            remote_id=document.remote_id,
                            revision=document.revision,
                        )
                    }"
                )
            except DocumentBlocked as exc:
                if part is not None:
                    self.delivery.discard_part(part)
                self.store.mark_blocked(record.local_id, error_category=exc.reason, now=self._now())
                counts.blocked += 1
                return
            except InvalidDocument:
                if part is not None:
                    self.delivery.discard_part(part)
                self.store.mark_failed(
                    record.local_id,
                    error_category="invalid_document",
                    attempts=total_attempts,
                    now=self._now(),
                )
                counts.failed += 1
                return
            except DocumentUnavailable:
                if part is not None:
                    self.delivery.discard_part(part)
                self.store.mark_failed(
                    record.local_id,
                    error_category="document_unavailable",
                    attempts=total_attempts,
                    now=self._now(),
                )
                counts.failed += 1
                return
            except RateLimited:
                if part is not None:
                    self.delivery.discard_part(part)
                self.store.mark_failed(
                    record.local_id,
                    error_category="rate_limited",
                    attempts=total_attempts,
                    now=self._now(),
                )
                counts.failed += 1
                raise
            except ProviderChanged:
                if part is not None:
                    self.delivery.discard_part(part)
                self.store.mark_failed(
                    record.local_id,
                    error_category="provider_changed",
                    attempts=total_attempts,
                    now=self._now(),
                )
                counts.failed += 1
                raise
            except InvalidConfiguration:
                if part is not None:
                    self.delivery.discard_part(part)
                self.store.mark_failed(
                    record.local_id,
                    error_category="invalid_configuration",
                    attempts=total_attempts,
                    now=self._now(),
                )
                counts.failed += 1
                raise
            except StorageError as exc:
                if part is not None:
                    self.delivery.discard_part(part)
                self.store.mark_failed(
                    record.local_id,
                    error_category=exc.category,
                    attempts=total_attempts,
                    now=self._now(),
                )
                counts.failed += 1
                raise
            except StateError:
                if part is not None:
                    self.delivery.discard_part(part)
                raise
            except TransientProviderError as exc:
                if part is not None:
                    self.delivery.discard_part(part)
                if attempt >= account.max_attempts:
                    self.store.mark_failed(
                        record.local_id,
                        error_category=exc.category,
                        attempts=total_attempts,
                        now=self._now(),
                    )
                    counts.failed += 1
                    return
                delay = self._retry_delay(attempt)
                self.logger.bind(account_id=account.id, adapter_id=account.adapter).warning(
                    "document_retry_scheduled",
                    operation="download_document",
                    attempt=attempt,
                    error_category=exc.category,
                    delay_seconds=round(delay, 3),
                )
                await self._sleep(delay)
            except Exception:
                if part is not None:
                    self.delivery.discard_part(part)
                self.store.mark_failed(
                    record.local_id,
                    error_category="internal_error",
                    attempts=total_attempts,
                    now=self._now(),
                )
                counts.failed += 1
                self.logger.bind(account_id=account.id, adapter_id=account.adapter).warning(
                    "document_processing_failed",
                    operation="download_document",
                    error_category="internal_error",
                )
                return
            else:
                self._publish_staged_document(
                    account,
                    record,
                    digest=digest,
                    size_bytes=size_bytes,
                    staged_name=staged_name,
                    destination_relpath=destination_relpath,
                    total_attempts=total_attempts,
                    counts=counts,
                )
                return
        return

    async def run_account(
        self, account_id: str, *, manual: bool = False, force: bool = False
    ) -> AccountRunSummary:
        account = self.config.account(account_id)
        if account is None:
            raise InvalidConfiguration(f"unknown account {account_id!r}")
        if not account.enabled:
            raise InvalidConfiguration(f"account {account_id!r} is disabled")
        if force and not manual:
            raise InvalidConfiguration("force is only allowed for an explicit manual account fetch")
        try:
            with account_lock(self.store.locks_dir, account.id):
                record, _created = self.store.ensure_account_identity(
                    account.id, account.adapter, account.output, now=self._now()
                )
                now = self._now()
                if record.paused_reason is not None and (force or not manual):
                    skip_reason = record.paused_reason or "paused"
                    self.store.record_account_skip(
                        account.id,
                        now=now,
                        outcome="blocked",
                        skip_reason=skip_reason,
                        next_due_at=None,
                    )
                    self.logger.bind(account_id=account.id, adapter_id=account.adapter).info(
                        "account_run_skipped",
                        operation="scan",
                        status="blocked",
                        skip_reason=skip_reason,
                        next_eligible_at=None,
                    )
                    return AccountRunSummary(
                        account_id=account.id,
                        status="blocked",
                        ok=False,
                        health=record.health,
                        error_category=record.last_error_category,
                        next_due_at=record.next_due_at,
                        skip_reason=skip_reason,
                    )
                required_interval = self._required_interval(account, manual=manual)
                try:
                    decision = self.store.reserve_run_slot(
                        account.adapter,
                        account.id,
                        required_interval_seconds=required_interval,
                        now=now,
                        force=force,
                    )
                except StateError as exc:
                    self.logger.bind(account_id=account.id, adapter_id=account.adapter).error(
                        "account_run_failed",
                        operation="scan",
                        status="failed",
                        error_category=exc.category,
                    )
                    return AccountRunSummary(
                        account_id=account.id,
                        status="failed",
                        ok=False,
                        health="error",
                        error_category=exc.category,
                        next_due_at=record.next_due_at,
                    )
                if not decision.allowed:
                    skip_reason = decision.reason or "minimum_interval"
                    next_eligible = decision.next_eligible_at
                    self.store.record_account_skip(
                        account.id,
                        now=now,
                        outcome="skipped",
                        skip_reason=skip_reason,
                        next_due_at=next_eligible,
                    )
                    self.logger.bind(account_id=account.id, adapter_id=account.adapter).info(
                        "account_run_skipped",
                        operation="scan",
                        status="skipped",
                        skip_reason=skip_reason,
                        next_eligible_at=to_iso(next_eligible) if next_eligible else None,
                    )
                    return AccountRunSummary(
                        account_id=account.id,
                        status="skipped",
                        ok=False,
                        health=record.health,
                        error_category=record.last_error_category,
                        next_due_at=next_eligible,
                        skip_reason=skip_reason,
                        next_eligible_at=next_eligible,
                    )
                if force:
                    self.logger.bind(account_id=account.id, adapter_id=account.adapter).warning(
                        "timing_gate_forced",
                        operation="scan",
                        status="forced",
                        skip_reason=None,
                    )
                return await self._run_account_async(account, now, force=force)
        except AccountLocked:
            now = self._now()
            self.logger.bind(account_id=account.id, adapter_id=account.adapter).info(
                "account_run_skipped",
                operation="scan",
                status="skipped",
                skip_reason="account_locked",
                next_eligible_at=to_iso(now),
            )
            locked_record = self.store.get_account(account.id)
            return AccountRunSummary(
                account_id=account.id,
                status="skipped",
                ok=False,
                health=locked_record.health if locked_record is not None else "unknown",
                error_category="account_locked",
                next_due_at=now,
                skip_reason="account_locked",
                next_eligible_at=now,
            )
        except StateConflict as exc:
            existing = self.store.get_account(account.id)
            if existing is not None:
                self.store.record_account_run(
                    account.id,
                    now=self._now(),
                    scan_completed=False,
                    next_due_at=None,
                    health="error",
                    error_category=exc.category,
                    cooldown_until=None,
                    paused_reason=existing.paused_reason,
                    outcome="failed",
                )
            self.logger.bind(account_id=account.id, adapter_id=account.adapter).error(
                "account_run_failed",
                operation="scan",
                status="failed",
                error_category=exc.category,
            )
            return AccountRunSummary(
                account_id=account.id,
                status="failed",
                ok=False,
                health="error",
                error_category="state_conflict",
            )
        except StateError as exc:
            self.logger.bind(account_id=account.id, adapter_id=account.adapter).error(
                "account_run_failed",
                operation="scan",
                status="failed",
                error_category=exc.category,
            )
            return AccountRunSummary(
                account_id=account.id,
                status="failed",
                ok=False,
                health="error",
                error_category=exc.category,
            )

    async def test_account(self, account_id: str) -> TestAccountSummary:
        account = self.config.account(account_id)
        if account is None:
            raise InvalidConfiguration(f"unknown account {account_id!r}")
        if not account.enabled:
            raise InvalidConfiguration(f"account {account_id!r} is disabled")
        try:
            with account_lock(self.store.locks_dir, account.id):
                record, _created = self.store.ensure_account_identity(
                    account.id, account.adapter, account.output, now=self._now()
                )
                now = self._now()
                required_interval = account.adapter_minimum_interval_seconds
                try:
                    decision = self.store.reserve_run_slot(
                        account.adapter,
                        account.id,
                        required_interval_seconds=required_interval,
                        now=now,
                        force=False,
                    )
                except StateError as exc:
                    return TestAccountSummary(
                        account_id=account.id,
                        status="failed",
                        ok=False,
                        error_category=exc.category,
                    )
                if not decision.allowed:
                    skip_reason = decision.reason or "minimum_interval"
                    next_eligible = decision.next_eligible_at
                    self.logger.bind(account_id=account.id, adapter_id=account.adapter).info(
                        "account_test_skipped",
                        operation="test_account",
                        status="skipped",
                        skip_reason=skip_reason,
                        next_eligible_at=to_iso(next_eligible) if next_eligible else None,
                    )
                    return TestAccountSummary(
                        account_id=account.id,
                        status="skipped",
                        ok=False,
                        error_category=record.last_error_category
                        if skip_reason == "provider_cooldown"
                        else None,
                        skip_reason=skip_reason,
                        next_eligible_at=next_eligible,
                    )
                self.store.mark_account_attempt(account.id, now)
                adapter: BaseAdapter | None = None
                incomplete_sources: tuple[dict[str, object], ...] = ()
                try:
                    context, _descriptor = self._build_context(account, account.adapter)
                    adapter = self.registry.create(account.adapter, context)
                    documents = await self._authenticate_and_list(account, adapter)
                    incomplete_sources = self._sanitize_listing_issues(adapter.listing_issues())
                    self.store.record_test_success(account.id, self._now())
                    summary = TestAccountSummary(
                        account_id=account.id,
                        status="partial" if incomplete_sources else "completed",
                        ok=not incomplete_sources,
                        listed=len(documents),
                        incomplete_sources=incomplete_sources,
                    )
                except FetcherError as exc:
                    health = "error"
                    paused_reason: str | None = record.paused_reason
                    cooldown_until: datetime | None = None
                    status = "failed"
                    if isinstance(exc, ReauthenticationRequired):
                        health = "reauth_required"
                        paused_reason = "reauthentication_required"
                        status = "blocked"
                    elif isinstance(exc, AuthenticationFailed):
                        health = "authentication_failed"
                    elif isinstance(exc, RateLimited):
                        health = "cooldown"
                        cooldown_until = self._cooldown_until(exc.retry_after_seconds, self._now())
                        self.store.set_gate_cooldown(
                            account.adapter, account.id, cooldown_until, self._now()
                        )
                    elif isinstance(exc, (ProviderChanged, TransientProviderError)):
                        health = "degraded"
                    self.store.record_test_failure(
                        account.id,
                        now=self._now(),
                        health=health,
                        error_category=exc.category,
                        paused_reason=paused_reason,
                        cooldown_until=cooldown_until,
                    )
                    summary = TestAccountSummary(
                        account_id=account.id,
                        status=status,
                        ok=False,
                        error_category=exc.category,
                    )
                except Exception:
                    self.store.record_test_failure(
                        account.id,
                        now=self._now(),
                        health="error",
                        error_category="internal_error",
                        paused_reason=record.paused_reason,
                    )
                    summary = TestAccountSummary(
                        account_id=account.id,
                        status="failed",
                        ok=False,
                        error_category="internal_error",
                    )
                finally:
                    if adapter is not None:
                        try:
                            await adapter.close()
                        except Exception:
                            self.logger.bind(account_id=account.id).warning(
                                "adapter_close_failed",
                                operation="test_account",
                                error_category="internal_error",
                            )
                self.logger.bind(account_id=account.id, adapter_id=account.adapter).info(
                    "account_test_completed",
                    operation="test_account",
                    status=summary.status,
                    listed=summary.listed,
                    incomplete_sources=len(incomplete_sources),
                    error_category=summary.error_category,
                )
                return summary
        except AccountLocked:
            now = self._now()
            return TestAccountSummary(
                account_id=account.id,
                status="skipped",
                ok=False,
                error_category="account_locked",
                skip_reason="account_locked",
                next_eligible_at=now,
            )
        except StateError as exc:
            return TestAccountSummary(
                account_id=account.id,
                status="failed",
                ok=False,
                error_category=exc.category,
            )

    async def enroll_account(
        self, account_id: str, interaction: EnrollmentInteraction
    ) -> AuthEnrollmentSummary:
        account = self.config.account(account_id)
        if account is None:
            raise InvalidConfiguration(f"unknown account {account_id!r}")
        if not account.enabled:
            raise InvalidConfiguration(f"account {account_id!r} is disabled")
        descriptor = self.registry.descriptor(account.adapter)
        if not descriptor.supports_interactive_enrollment:
            raise InvalidConfiguration(
                f"adapter {account.adapter!r} does not support interactive enrollment"
            )
        try:
            with account_lock(self.store.locks_dir, account.id):
                record, _created = self.store.ensure_account_identity(
                    account.id, account.adapter, account.output, now=self._now()
                )
                now = self._now()
                try:
                    decision = self.store.check_gate(
                        account.adapter,
                        account.id,
                        required_interval_seconds=account.adapter_minimum_interval_seconds,
                        now=now,
                    )
                except StateError as exc:
                    return AuthEnrollmentSummary(
                        account_id=account.id,
                        status="failed",
                        ok=False,
                        error_category=exc.category,
                    )
                if not decision.allowed:
                    skip_reason = decision.reason or "minimum_interval"
                    next_eligible = decision.next_eligible_at
                    self.logger.bind(account_id=account.id, adapter_id=account.adapter).info(
                        "account_auth_skipped",
                        operation="auth",
                        status="skipped",
                        skip_reason=skip_reason,
                        next_eligible_at=to_iso(next_eligible) if next_eligible else None,
                    )
                    return AuthEnrollmentSummary(
                        account_id=account.id,
                        status="skipped",
                        ok=False,
                        skip_reason=skip_reason,
                        next_eligible_at=next_eligible,
                    )
                adapter: BaseAdapter | None = None
                summary: AuthEnrollmentSummary
                try:
                    context, _descriptor = self._build_context(account, account.adapter)
                    adapter = self.registry.create(account.adapter, context)
                    await adapter.enroll_interactive(interaction)
                    self.store.record_test_success(account.id, self._now())
                    summary = AuthEnrollmentSummary(
                        account_id=account.id,
                        status="completed",
                        ok=True,
                    )
                except FetcherError as exc:
                    health = "error"
                    paused_reason: str | None = record.paused_reason
                    cooldown_until: datetime | None = None
                    status = "failed"
                    if isinstance(exc, ReauthenticationRequired):
                        health = "reauth_required"
                        paused_reason = "reauthentication_required"
                        status = "blocked"
                    elif isinstance(exc, AuthenticationFailed):
                        health = "authentication_failed"
                    elif isinstance(exc, RateLimited):
                        health = "cooldown"
                        cooldown_until = self._cooldown_until(exc.retry_after_seconds, self._now())
                        self.store.set_gate_cooldown(
                            account.adapter, account.id, cooldown_until, self._now()
                        )
                    elif isinstance(exc, (ProviderChanged, TransientProviderError)):
                        health = "degraded"
                    self.store.record_test_failure(
                        account.id,
                        now=self._now(),
                        health=health,
                        error_category=exc.category,
                        paused_reason=paused_reason,
                        cooldown_until=cooldown_until,
                    )
                    summary = AuthEnrollmentSummary(
                        account_id=account.id,
                        status=status,
                        ok=False,
                        error_category=exc.category,
                    )
                except Exception:
                    self.store.record_test_failure(
                        account.id,
                        now=self._now(),
                        health="error",
                        error_category="internal_error",
                        paused_reason=record.paused_reason,
                    )
                    summary = AuthEnrollmentSummary(
                        account_id=account.id,
                        status="failed",
                        ok=False,
                        error_category="internal_error",
                    )
                finally:
                    if adapter is not None:
                        try:
                            await adapter.close()
                        except Exception:
                            self.logger.bind(account_id=account.id).warning(
                                "adapter_close_failed",
                                operation="auth",
                                error_category="internal_error",
                            )
                self.logger.bind(account_id=account.id, adapter_id=account.adapter).info(
                    "account_auth_completed",
                    operation="auth",
                    status=summary.status,
                    error_category=summary.error_category,
                )
                return summary
        except AccountLocked:
            now = self._now()
            return AuthEnrollmentSummary(
                account_id=account.id,
                status="skipped",
                ok=False,
                error_category="account_locked",
                skip_reason="account_locked",
                next_eligible_at=now,
            )
        except StateError as exc:
            return AuthEnrollmentSummary(
                account_id=account.id,
                status="failed",
                ok=False,
                error_category=exc.category,
            )

    async def retry_document(
        self,
        account_id: str,
        local_id: str,
        *,
        confirm_uncertain: bool,
    ) -> RetryDocumentSummary:
        account = self.config.account(account_id)
        if account is None:
            raise InvalidConfiguration(f"unknown account {account_id!r}")
        if not account.enabled:
            raise InvalidConfiguration(f"account {account_id!r} is disabled")
        if not confirm_uncertain:
            return RetryDocumentSummary(
                account_id=account.id,
                local_id=local_id,
                status="error",
                ok=False,
                outcome="confirmation_required",
                error_category="confirmation_required",
            )
        try:
            with account_lock(self.store.locks_dir, account.id):
                record = self.store.get_document_by_local_id(account.id, local_id)
                if record is None:
                    return RetryDocumentSummary(
                        account_id=account.id,
                        local_id=local_id,
                        status="error",
                        ok=False,
                        outcome="not_found",
                        error_category="document_not_found",
                    )
                if record.state != "delivery_uncertain":
                    return RetryDocumentSummary(
                        account_id=account.id,
                        local_id=local_id,
                        status="error",
                        ok=False,
                        outcome="not_retryable",
                        error_category="not_retryable",
                    )
                if (
                    record.destination_relpath is None
                    or record.digest is None
                    or record.size_bytes is None
                    or record.staged_name is None
                ):
                    return RetryDocumentSummary(
                        account_id=account.id,
                        local_id=local_id,
                        status="error",
                        ok=False,
                        outcome="error",
                        error_category="state_incomplete",
                    )
                now = self._now()
                try:
                    self.delivery.validate_layout()
                    snapshot = self.delivery.inspect_destination(record.destination_relpath)
                except FetcherError as exc:
                    return RetryDocumentSummary(
                        account_id=account.id,
                        local_id=local_id,
                        status="error",
                        ok=False,
                        outcome="error",
                        error_category=exc.category,
                    )
                if snapshot.exists:
                    if (
                        snapshot.digest == record.digest
                        and snapshot.size_bytes == record.size_bytes
                    ):
                        self.store.mark_handed_off(record.local_id, now=now)
                        self.delivery.remove_staged(account.id, record.staged_name)
                        return RetryDocumentSummary(
                            account_id=account.id,
                            local_id=local_id,
                            status="ok",
                            ok=True,
                            outcome="reconciled",
                        )
                    return RetryDocumentSummary(
                        account_id=account.id,
                        local_id=local_id,
                        status="error",
                        ok=False,
                        outcome="conflict",
                        error_category="destination_conflict",
                    )

                try:
                    staged_info = self.delivery.staged_info(account.id, record.staged_name)
                except FetcherError as exc:
                    return RetryDocumentSummary(
                        account_id=account.id,
                        local_id=local_id,
                        status="error",
                        ok=False,
                        outcome="error",
                        error_category=exc.category,
                    )
                if staged_info is None or staged_info != (
                    record.size_bytes,
                    record.digest,
                ):
                    self.store.mark_delivery_uncertain(
                        record.local_id,
                        error_category="staged_missing"
                        if staged_info is None
                        else "staged_corrupt",
                        now=now,
                    )
                    return RetryDocumentSummary(
                        account_id=account.id,
                        local_id=local_id,
                        status="error",
                        ok=False,
                        outcome="error",
                        error_category="staged_missing"
                        if staged_info is None
                        else "staged_corrupt",
                    )
                try:
                    validate_pdf(
                        self.delivery.staged_path_for(account.id, record.staged_name),
                        size_bytes=record.size_bytes,
                    )
                except FetcherError as exc:
                    self.store.mark_delivery_uncertain(
                        record.local_id, error_category="staged_corrupt", now=now
                    )
                    return RetryDocumentSummary(
                        account_id=account.id,
                        local_id=local_id,
                        status="error",
                        ok=False,
                        outcome="error",
                        error_category=exc.category,
                    )

                self.store.mark_pending_delivery(
                    record.local_id,
                    digest=record.digest,
                    size_bytes=record.size_bytes,
                    staged_name=record.staged_name,
                    destination_relpath=record.destination_relpath,
                    attempts=record.attempts,
                    now=now,
                )
                self.store.mark_publication_started(record.local_id, now)
                try:
                    result = self.delivery.publish_staged(
                        account.id,
                        record.staged_name,
                        record.destination_relpath,
                        expected_digest=record.digest,
                        expected_size=record.size_bytes,
                    )
                except FetcherError as exc:
                    error_category = (
                        "destination_conflict"
                        if isinstance(exc, DestinationConflict)
                        else exc.category
                    )
                    self.store.mark_delivery_uncertain(
                        record.local_id,
                        error_category=error_category,
                        now=self._now(),
                    )
                    return RetryDocumentSummary(
                        account_id=account.id,
                        local_id=local_id,
                        status="error",
                        ok=False,
                        outcome="error",
                        error_category=error_category,
                    )
                self.store.mark_handed_off(record.local_id, now=self._now())
                self.delivery.remove_staged(account.id, record.staged_name)
                outcome = "handed_off" if result.status == "published" else "reconciled"
                summary = RetryDocumentSummary(
                    account_id=account.id,
                    local_id=local_id,
                    status="ok",
                    ok=True,
                    outcome=outcome,
                )
                self.logger.bind(account_id=account.id).info(
                    "uncertain_retry_completed",
                    operation="retry",
                    status="ok",
                    outcome=outcome,
                )
                return summary
        except AccountLocked:
            return RetryDocumentSummary(
                account_id=account.id,
                local_id=local_id,
                status="locked",
                ok=False,
                outcome="locked",
                error_category="account_locked",
            )

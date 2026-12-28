# SPDX-License-Identifier: GPL-3.0-or-later
"""End-to-end acquisition, deduplication, isolation and recovery tests."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path

import pytest

from paperless_portal_fetcher.adapters.fixture.pdf import make_pdf
from paperless_portal_fetcher.core.errors import CapacityExceeded, StorageError
from paperless_portal_fetcher.core.pdf import validate_pdf
from tests.helpers import Harness, config_yaml

ENV = {
    "A_USER": "fixture-user-a",
    "A_PASS": "fixture-pass-a-secret",
    "B_USER": "fixture-user-b",
    "B_PASS": "fixture-pass-b-secret",
}


def _account(
    account_id: str,
    output: str,
    documents: list[dict[str, object]],
    *,
    username_env: str = "A_USER",
    password_env: str = "A_PASS",
    settings: dict[str, object] | None = None,
    **extra: object,
) -> dict[str, object]:
    merged_settings: dict[str, object] = {"documents": documents}
    if settings:
        merged_settings.update(settings)
    account: dict[str, object] = {
        "id": account_id,
        "adapter": "fixture",
        "output": output,
        "secrets": {"username": username_env, "password": password_env},
        "settings": merged_settings,
    }
    account.update(extra)
    return account


def _consume_files(harness: Harness) -> list[Path]:
    return sorted(path for path in (harness.handoff / "consume").rglob("*") if path.is_file())


def _staging_files(harness: Harness) -> list[Path]:
    return sorted(path for path in (harness.handoff / "staging").rglob("*") if path.is_file())


async def test_multiple_accounts_duplicates_revisions_and_restart(
    harness_factory: Callable[..., Harness],
) -> None:
    shared_text = "Shared synthetic content"
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [
                    {
                        "remote_id": "doc-1",
                        "filename": "invoice.pdf",
                        "revision": "1",
                        "text": shared_text,
                    },
                    {
                        "remote_id": "doc-alias",
                        "filename": "document.pdf",
                        "revision": "1",
                        "text": shared_text,
                    },
                    {
                        "remote_id": "doc-2",
                        "filename": "statement.pdf",
                        "text": "Unique account A statement",
                    },
                ],
                settings={"pagination_size": 1},
            ),
            _account(
                "account-b",
                "person-b/fixture",
                [
                    {
                        "remote_id": "doc-shared-b",
                        "filename": "invoice.pdf",
                        "revision": "1",
                        "text": shared_text,
                    }
                ],
                username_env="B_USER",
                password_env="B_PASS",
            ),
        ]
    )
    harness = harness_factory(config, env=ENV)
    summary_a = await harness.runner.run_account("account-a")
    assert summary_a.ok is True
    assert summary_a.listed == 3
    assert summary_a.handed_off == 2
    assert summary_a.duplicates == 1
    assert summary_a.failed == 0
    assert summary_a.blocked == 0
    assert summary_a.uncertain == 0
    summary_b = await harness.runner.run_account("account-b")
    assert summary_b.ok is True
    assert summary_b.handed_off == 1
    assert len(_consume_files(harness)) == 3
    assert _staging_files(harness) == []

    counts_a = harness.store.document_counts("account-a")
    assert counts_a == {"handed_off": 2, "duplicate_alias": 1}
    assert harness.store.document_counts("account-b") == {"handed_off": 1}
    alias = harness.store.get_document_by_identity("account-a", "fixture", "doc-alias", "1")
    assert alias is not None
    assert alias.state == "duplicate_alias"
    assert alias.canonical_local_id is not None
    assert "fixture-pass-a-secret" not in repr(alias)

    # Reload into fresh Store/Runner objects and confirm no re-delivery.
    harness.reload()
    second_a = await harness.runner.run_account("account-a")
    assert second_a.ok is True
    assert second_a.handed_off == 0
    assert second_a.duplicates == 0
    assert second_a.skipped == 3
    second_b = await harness.runner.run_account("account-b")
    assert second_b.skipped == 1
    assert len(_consume_files(harness)) == 3
    assert _staging_files(harness) == []

    # A new revision with changed content is delivered independently.
    updated_config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [
                    {
                        "remote_id": "doc-1",
                        "filename": "invoice.pdf",
                        "revision": "2",
                        "text": "Changed revision two content",
                    },
                    {
                        "remote_id": "doc-alias",
                        "filename": "document.pdf",
                        "revision": "1",
                        "text": shared_text,
                    },
                    {
                        "remote_id": "doc-2",
                        "filename": "statement.pdf",
                        "text": "Unique account A statement",
                    },
                ],
                settings={"pagination_size": 1},
            ),
            _account(
                "account-b",
                "person-b/fixture",
                [],
                username_env="B_USER",
                password_env="B_PASS",
            ),
        ]
    )
    harness.reload(config_text=updated_config)
    revision_summary = await harness.runner.run_account("account-a")
    assert revision_summary.handed_off == 1
    assert revision_summary.skipped == 2
    assert len(_consume_files(harness)) == 4
    assert harness.store.document_counts("account-a") == {
        "handed_off": 3,
        "duplicate_alias": 1,
    }


async def test_document_failures_are_isolated_and_never_published(
    harness_factory: Callable[..., Harness],
) -> None:
    documents: list[dict[str, object]] = [
        {"remote_id": "good", "filename": "good.pdf", "text": "Valid content"},
        {"remote_id": "html", "filename": "login.pdf", "content": "html"},
        {
            "remote_id": "malformed",
            "filename": "bad.pdf",
            "content": "malformed_pdf",
        },
        {
            "remote_id": "truncated",
            "filename": "short.pdf",
            "content": "truncated_pdf",
        },
        {"remote_id": "empty", "filename": "empty.pdf", "content": "empty"},
        {
            "remote_id": "encrypted",
            "filename": "secret.pdf",
            "content": "encrypted_pdf",
        },
        {
            "remote_id": "size-mismatch",
            "filename": "size.pdf",
            "declared_size": 999999,
        },
        {
            "remote_id": "wrong-type",
            "filename": "wrong.pdf",
            "content_type": "text/plain",
        },
        {
            "remote_id": "unavailable",
            "filename": "gone.pdf",
            "download_error": "unavailable",
        },
        {
            "remote_id": "adapter-invalid",
            "filename": "invalid.pdf",
            "download_error": "invalid_document",
        },
        {
            "remote_id": "partial",
            "filename": "partial.pdf",
            "download_error": "partial",
        },
    ]
    harness = harness_factory(
        config_yaml(
            [
                _account(
                    "account-a",
                    "person-a/fixture",
                    documents,
                    max_attempts=2,
                    request_timeout_seconds=5,
                )
            ],
            defaults={"interval_seconds": 60},
        ),
        env=ENV,
    )
    summary = await harness.runner.run_account("account-a")
    assert summary.status == "partial"
    assert summary.ok is False
    assert summary.health == "degraded"
    assert summary.listed == len(documents)
    assert summary.handed_off == 1
    assert summary.failed == 9
    assert summary.blocked == 1
    assert summary.uncertain == 0
    assert len(_consume_files(harness)) == 1
    assert _consume_files(harness)[0].name.startswith("good-")
    assert _staging_files(harness) == []
    counts = harness.store.document_counts("account-a")
    assert counts["handed_off"] == 1
    assert counts["blocked"] == 1
    assert counts["failed"] == 9
    encrypted = harness.store.get_document_by_identity("account-a", "fixture", "encrypted", None)
    assert encrypted is not None
    assert encrypted.state == "blocked"
    assert encrypted.error_category == "encrypted_pdf"
    record = harness.store.get_account("account-a")
    assert record is not None
    assert record.health == "degraded"
    assert record.last_scan_at is not None


async def test_transient_download_and_list_retries_bounded(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [
                    {
                        "remote_id": "transient-doc",
                        "filename": "transient.pdf",
                        "download_error": "transient",
                        "download_transient_failures": 1,
                    }
                ],
            ),
            _account(
                "account-b",
                "person-b/fixture",
                [{"remote_id": "doc-b", "filename": "b.pdf"}],
                username_env="B_USER",
                password_env="B_PASS",
                settings={
                    "list_error": "transient",
                    "list_transient_failures": 1,
                },
            ),
        ],
        defaults={"max_attempts": 3, "interval_seconds": 60},
    )
    harness = harness_factory(config, env=ENV)
    summary_a = await harness.runner.run_account("account-a")
    assert summary_a.ok is True
    assert summary_a.handed_off == 1
    assert len(harness.sleeps) == 1
    assert 0.5 <= harness.sleeps[0] <= 1.0
    summary_b = await harness.runner.run_account("account-b")
    assert summary_b.ok is True
    assert summary_b.handed_off == 1
    assert len(harness.sleeps) == 2


async def test_rate_limit_cooldown_is_persisted_and_honored(
    harness_factory: Callable[..., Harness],
) -> None:
    limited_doc = {
        "remote_id": "limited-doc",
        "filename": "limited.pdf",
        "download_error": "rate_limited",
        "retry_after_seconds": 120,
    }
    harness = harness_factory(
        config_yaml(
            [
                _account(
                    "account-a",
                    "person-a/fixture",
                    [limited_doc],
                )
            ],
            defaults={"interval_seconds": 60, "max_attempts": 2},
        ),
        env=ENV,
    )
    summary = await harness.runner.run_account("account-a")
    assert summary.ok is False
    assert summary.health == "cooldown"
    assert summary.error_category == "rate_limited"
    assert summary.failed == 1
    assert summary.next_due_at is not None
    assert summary.next_due_at >= harness.clock() + timedelta(seconds=120)
    record = harness.store.get_account("account-a")
    assert record is not None
    assert record.cooldown_until is not None
    assert record.cooldown_until >= harness.clock() + timedelta(seconds=120)

    # Both manual and scheduled runs are skipped while cooling down.
    harness.clock.advance(10)
    skipped = await harness.runner.run_account("account-a", manual=True)
    assert skipped.status == "skipped"
    assert skipped.skip_reason == "provider_cooldown"
    assert skipped.ok is False
    assert _consume_files(harness) == []

    # After the cooldown expires, a fixed document succeeds.
    fixed_config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [{"remote_id": "limited-doc", "filename": "limited.pdf"}],
            )
        ],
        defaults={"interval_seconds": 60},
    )
    harness.reload(config_text=fixed_config)
    harness.clock.advance(130)
    recovered = await harness.runner.run_account("account-a", manual=True)
    assert recovered.ok is True
    assert recovered.handed_off == 1
    assert len(_consume_files(harness)) == 1


async def test_account_failure_isolation_pause_and_manual_recovery(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "bad-auth",
                "person-bad/auth",
                [{"remote_id": "x", "filename": "x.pdf"}],
                settings={"auth_failure": "invalid_credentials"},
                username_env="B_USER",
                password_env="B_PASS",
            ),
            _account(
                "expiring",
                "person-expiring/inbox",
                [{"remote_id": "exp-1", "filename": "exp.pdf"}],
                settings={"session_expiry_scans": 1},
            ),
            _account(
                "changed",
                "person-changed/inbox",
                [{"remote_id": "chg-1", "filename": "chg.pdf"}],
                settings={"list_error": "provider_changed"},
                username_env="B_USER",
                password_env="B_PASS",
            ),
            _account(
                "good",
                "person-good/inbox",
                [{"remote_id": "good-1", "filename": "good.pdf"}],
            ),
        ],
        defaults={"interval_seconds": 60},
    )
    harness = harness_factory(config, env=ENV)
    bad = await harness.runner.run_account("bad-auth")
    assert bad.ok is False
    assert bad.health == "authentication_failed"
    assert bad.error_category == "authentication_failed"

    changed = await harness.runner.run_account("changed")
    assert changed.ok is False
    assert changed.health == "degraded"
    assert changed.error_category == "provider_changed"

    good = await harness.runner.run_account("good")
    assert good.ok is True
    assert good.handed_off == 1

    first_expiring = await harness.runner.run_account("expiring")
    assert first_expiring.ok is True
    assert first_expiring.handed_off == 1

    second_expiring = await harness.runner.run_account("expiring")
    assert second_expiring.ok is False
    assert second_expiring.status == "blocked"
    assert second_expiring.health == "reauth_required"
    assert second_expiring.error_category == "reauthentication_required"
    record = harness.store.get_account("expiring")
    assert record is not None
    assert record.paused_reason == "reauthentication_required"
    assert record.last_attempt_at is not None
    last_attempt = record.last_attempt_at

    # Scheduled runs do not retry a paused account.
    harness.clock.advance(5)
    paused_skip = await harness.runner.run_account("expiring", manual=False)
    assert paused_skip.status == "blocked"
    record = harness.store.get_account("expiring")
    assert record is not None
    assert record.last_attempt_at == last_attempt

    # Manual operator run after the fixture session was discarded clears the pause.
    manual_recovery = await harness.runner.run_account("expiring", manual=True)
    assert manual_recovery.ok is True
    assert manual_recovery.skipped == 1
    record = harness.store.get_account("expiring")
    assert record is not None
    assert record.paused_reason is None
    assert record.health == "healthy"


async def test_concurrent_runs_for_same_account_do_not_overlap(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [{"remote_id": "doc-1", "filename": "doc.pdf"}],
                settings={"list_delay_seconds": 0.05},
            )
        ]
    )
    harness = harness_factory(config, env=ENV)
    first, second = await asyncio.gather(
        harness.runner.run_account("account-a", manual=True),
        harness.runner.run_account("account-a", manual=True),
    )
    summaries = [first, second]
    assert sorted(summary.ok for summary in summaries) == [False, True]
    locked = next(summary for summary in summaries if not summary.ok)
    assert locked.status == "skipped"
    assert locked.skip_reason == "account_locked"
    assert locked.error_category == "account_locked"
    assert len(_consume_files(harness)) == 1


async def test_listing_failure_and_unknown_adapter_exception_are_safe(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "limited-list",
                "person-limited/inbox",
                [],
                settings={"list_error": "rate_limited", "list_retry_after_seconds": 30},
            ),
            _account(
                "transient-list",
                "person-transient/inbox",
                [],
                settings={"list_error": "transient", "list_transient_failures": 5},
            ),
        ],
        defaults={"max_attempts": 2, "interval_seconds": 60},
    )
    harness = harness_factory(config, env=ENV)
    limited = await harness.runner.run_account("limited-list")
    assert limited.status == "failed"
    assert limited.health == "cooldown"
    assert limited.error_category == "rate_limited"
    transient = await harness.runner.run_account("transient-list")
    assert transient.status == "failed"
    assert transient.health == "degraded"
    assert transient.error_category == "transient_provider_error"
    assert len(harness.sleeps) == 1


async def test_recovery_republishes_demonstrably_unpublished_pending_work(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [{"remote_id": "doc-1", "filename": "invoice.pdf"}],
            )
        ]
    )
    harness = harness_factory(config, env=ENV)
    harness.store.ensure_account_identity(
        "account-a", "fixture", "person-a/fixture", now=harness.clock()
    )
    document = harness.store.create_document(
        account_id="account-a",
        adapter_id="fixture",
        remote_id="doc-1",
        revision=None,
        filename="invoice.pdf",
        content_type="application/pdf",
        declared_size=None,
        now=harness.clock(),
    )
    payload = make_pdf("Recovered pending content")

    async def chunks() -> AsyncIterator[bytes]:
        yield payload

    part = await harness.delivery.stage_stream(
        "account-a", document.local_id, chunks(), max_bytes=100000
    )
    validate_pdf(part.path, size_bytes=part.size_bytes)
    staged_name = harness.delivery.promote_staged_part("account-a", part)
    destination = "person-a/fixture/" + harness.delivery.output_filename(
        "invoice.pdf",
        account_id="account-a",
        adapter_id="fixture",
        remote_id="doc-1",
        revision=None,
    )
    harness.store.mark_pending_delivery(
        document.local_id,
        digest=part.digest,
        size_bytes=part.size_bytes,
        staged_name=staged_name,
        destination_relpath=destination,
        attempts=1,
        now=harness.clock(),
    )
    staging_dir = harness.delivery.account_staging_dir("account-a")
    (staging_dir / "unreferenced.part").write_bytes(b"stale")
    (staging_dir / "unreferenced.staged").write_bytes(b"stale")

    summary = await harness.runner.run_account("account-a")
    assert summary.ok is True
    assert summary.recovered == 1
    assert summary.skipped == 1
    assert len(_consume_files(harness)) == 1
    assert _staging_files(harness) == []
    record = harness.store.get_document_by_local_id("account-a", document.local_id)
    assert record is not None
    assert record.state == "handed_off"


async def test_recovery_reconciles_matching_and_protects_conflicting_destinations(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [
                    {"remote_id": "doc-match", "filename": "match.pdf"},
                    {"remote_id": "doc-conflict", "filename": "conflict.pdf"},
                ],
            )
        ]
    )
    harness = harness_factory(config, env=ENV)
    harness.store.ensure_account_identity(
        "account-a", "fixture", "person-a/fixture", now=harness.clock()
    )

    async def stage_and_mark(
        remote_id: str, filename: str, text: str
    ) -> tuple[str, str, str, bytes]:
        document = harness.store.create_document(
            account_id="account-a",
            adapter_id="fixture",
            remote_id=remote_id,
            revision=None,
            filename=filename,
            content_type="application/pdf",
            declared_size=None,
            now=harness.clock(),
        )
        payload = make_pdf(text)

        async def chunks() -> AsyncIterator[bytes]:
            yield payload

        part = await harness.delivery.stage_stream(
            "account-a", document.local_id, chunks(), max_bytes=100000
        )
        staged_name = harness.delivery.promote_staged_part("account-a", part)
        destination = "person-a/fixture/" + harness.delivery.output_filename(
            filename,
            account_id="account-a",
            adapter_id="fixture",
            remote_id=remote_id,
            revision=None,
        )
        harness.store.mark_pending_delivery(
            document.local_id,
            digest=part.digest,
            size_bytes=part.size_bytes,
            staged_name=staged_name,
            destination_relpath=destination,
            attempts=1,
            now=harness.clock(),
        )
        harness.store.mark_publication_started(document.local_id, harness.clock())
        return document.local_id, destination, staged_name, payload

    match_local_id, match_destination, _match_staged, payload = await stage_and_mark(
        "doc-match", "match.pdf", "Matching existing content"
    )
    destination_path = harness.handoff / "consume" / match_destination
    destination_path.parent.mkdir(parents=True)
    destination_path.write_bytes(payload)
    harness.delivery.account_staging_dir("account-a").joinpath("stale.part").write_bytes(b"x")

    conflict_local_id, conflict_destination, conflict_staged, _ = await stage_and_mark(
        "doc-conflict", "conflict.pdf", "Conflict pending content"
    )
    conflict_path = harness.handoff / "consume" / conflict_destination
    conflict_path.write_bytes(b"different existing file")

    summary = await harness.runner.run_account("account-a")
    assert summary.reconciled >= 1
    assert summary.uncertain >= 1
    assert summary.ok is False
    assert summary.status == "partial"

    match_record = harness.store.get_document_by_local_id("account-a", match_local_id)
    assert match_record is not None
    assert match_record.state == "handed_off"
    assert not harness.delivery.staged_path_for("account-a", _match_staged).exists()

    conflict_record = harness.store.get_document_by_local_id("account-a", conflict_local_id)
    assert conflict_record is not None
    assert conflict_record.state == "delivery_uncertain"
    assert conflict_record.error_category == "destination_conflict"
    assert conflict_path.read_bytes() == b"different existing file"
    assert harness.delivery.staged_path_for("account-a", conflict_staged).exists()

    # Retrying the conflict with acknowledgement still refuses to overwrite.
    retry = await harness.runner.retry_document(
        "account-a", conflict_local_id, confirm_uncertain=True
    )
    assert retry.ok is False
    assert retry.outcome == "conflict"
    assert conflict_path.read_bytes() == b"different existing file"


async def test_uncertain_delivery_workflow_and_staged_retention(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [{"remote_id": "doc-1", "filename": "invoice.pdf"}],
            )
        ]
    )
    harness = harness_factory(config, env=ENV)
    harness.store.ensure_account_identity(
        "account-a", "fixture", "person-a/fixture", now=harness.clock()
    )
    document = harness.store.create_document(
        account_id="account-a",
        adapter_id="fixture",
        remote_id="doc-1",
        revision=None,
        filename="invoice.pdf",
        content_type="application/pdf",
        declared_size=None,
        now=harness.clock(),
    )
    payload = make_pdf("Uncertain delivery content")

    async def chunks() -> AsyncIterator[bytes]:
        yield payload

    part = await harness.delivery.stage_stream(
        "account-a", document.local_id, chunks(), max_bytes=100000
    )
    staged_name = harness.delivery.promote_staged_part("account-a", part)
    destination = "person-a/fixture/" + harness.delivery.output_filename(
        "invoice.pdf",
        account_id="account-a",
        adapter_id="fixture",
        remote_id="doc-1",
        revision=None,
    )
    harness.store.mark_pending_delivery(
        document.local_id,
        digest=part.digest,
        size_bytes=part.size_bytes,
        staged_name=staged_name,
        destination_relpath=destination,
        attempts=1,
        now=harness.clock(),
    )
    # Simulate a crash after publication was started but before its outcome was
    # ledgered and with no visible destination file.
    harness.store.mark_publication_started(document.local_id, harness.clock())

    summary = await harness.runner.run_account("account-a")
    assert summary.ok is False
    assert summary.uncertain == 1
    assert summary.status == "partial"
    assert _consume_files(harness) == []
    assert harness.delivery.staged_path_for("account-a", staged_name).exists()
    record = harness.store.get_document_by_local_id("account-a", document.local_id)
    assert record is not None
    assert record.state == "delivery_uncertain"
    assert record.error_category == "delivery_uncertain"

    # Confirmation is required before a potentially duplicate retry.
    without_confirmation = await harness.runner.retry_document(
        "account-a", document.local_id, confirm_uncertain=False
    )
    assert without_confirmation.ok is False
    assert without_confirmation.outcome == "confirmation_required"
    assert _consume_files(harness) == []
    record = harness.store.get_document_by_local_id("account-a", document.local_id)
    assert record is not None and record.state == "delivery_uncertain"

    retry = await harness.runner.retry_document(
        "account-a", document.local_id, confirm_uncertain=True
    )
    assert retry.ok is True
    assert retry.outcome == "handed_off"
    assert len(_consume_files(harness)) == 1
    assert _consume_files(harness)[0].read_bytes() == payload
    assert not harness.delivery.staged_path_for("account-a", staged_name).exists()
    record = harness.store.get_document_by_local_id("account-a", document.local_id)
    assert record is not None and record.state == "handed_off"

    again = await harness.runner.retry_document(
        "account-a", document.local_id, confirm_uncertain=True
    )
    assert again.ok is False
    assert again.outcome == "not_retryable"
    assert len(_consume_files(harness)) == 1


async def test_uncertain_missing_staged_and_reconcile_appearance(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [{"remote_id": "doc-1", "filename": "invoice.pdf"}],
            )
        ]
    )
    harness = harness_factory(config, env=ENV)
    harness.store.ensure_account_identity(
        "account-a", "fixture", "person-a/fixture", now=harness.clock()
    )
    document = harness.store.create_document(
        account_id="account-a",
        adapter_id="fixture",
        remote_id="doc-1",
        revision=None,
        filename="invoice.pdf",
        content_type="application/pdf",
        declared_size=None,
        now=harness.clock(),
    )
    payload = make_pdf("Appearing destination")

    async def chunks() -> AsyncIterator[bytes]:
        yield payload

    part = await harness.delivery.stage_stream(
        "account-a", document.local_id, chunks(), max_bytes=100000
    )
    staged_name = harness.delivery.promote_staged_part("account-a", part)
    destination = "person-a/fixture/" + harness.delivery.output_filename(
        "invoice.pdf",
        account_id="account-a",
        adapter_id="fixture",
        remote_id="doc-1",
        revision=None,
    )
    harness.store.mark_pending_delivery(
        document.local_id,
        digest=part.digest,
        size_bytes=part.size_bytes,
        staged_name=staged_name,
        destination_relpath=destination,
        attempts=1,
        now=harness.clock(),
    )
    harness.store.mark_publication_started(document.local_id, harness.clock())

    first = await harness.runner.run_account("account-a")
    assert first.uncertain == 1
    staged_path = harness.delivery.staged_path_for("account-a", staged_name)
    assert staged_path.exists()
    staged_path.unlink()

    missing_retry = await harness.runner.retry_document(
        "account-a", document.local_id, confirm_uncertain=True
    )
    assert missing_retry.ok is False
    assert missing_retry.error_category == "staged_missing"
    record = harness.store.get_document_by_local_id("account-a", document.local_id)
    assert record is not None and record.error_category == "staged_missing"

    # If the destination appears later with matching complete bytes, scan reconciles it.
    destination_path = harness.handoff / "consume" / destination
    destination_path.parent.mkdir(parents=True)
    destination_path.write_bytes(payload)
    second = await harness.runner.run_account("account-a")
    assert second.reconciled == 1
    record = harness.store.get_document_by_local_id("account-a", document.local_id)
    assert record is not None and record.state == "handed_off"
    assert len(_consume_files(harness)) == 1


async def test_request_timeouts_bound_listing_and_downloads(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "slow-list",
                "slow-list/inbox",
                [],
                settings={"list_delay_seconds": 2},
                request_timeout_seconds=1,
                max_attempts=1,
            ),
            _account(
                "slow-download",
                "slow-download/inbox",
                [
                    {
                        "remote_id": "slow-doc",
                        "filename": "slow.pdf",
                        "download_delay_seconds": 2,
                    }
                ],
                username_env="B_USER",
                password_env="B_PASS",
                request_timeout_seconds=1,
                max_attempts=1,
            ),
        ],
        defaults={"interval_seconds": 60},
    )
    harness = harness_factory(config, env=ENV)
    list_summary = await harness.runner.run_account("slow-list")
    assert list_summary.ok is False
    assert list_summary.status == "failed"
    assert list_summary.error_category == "transient_provider_error"
    download_summary = await harness.runner.run_account("slow-download")
    assert download_summary.ok is False
    assert download_summary.status == "partial"
    assert download_summary.failed == 1
    assert _consume_files(harness) == []
    assert _staging_files(harness) == []


async def test_storage_failure_and_symlink_routes_fail_closed(
    harness_factory: Callable[..., Harness],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [{"remote_id": "doc-1", "filename": "invoice.pdf"}],
            )
        ]
    )
    harness = harness_factory(config, env=ENV)
    outside = harness.root / "outside"
    outside.mkdir()
    (harness.handoff / "consume" / "person-a").symlink_to(outside)
    summary = await harness.runner.run_account("account-a")
    assert summary.ok is False
    assert summary.status == "failed"
    assert summary.health == "error"
    assert summary.uncertain == 1
    assert summary.error_category == "unsupported_handoff_layout"
    assert list(outside.iterdir()) == []
    assert _consume_files(harness) == []

    # Simulate staging capacity exhaustion and ensure no partial file is visible.
    config_ok = config_yaml(
        [
            _account(
                "account-b",
                "person-b/fixture",
                [{"remote_id": "doc-2", "filename": "invoice2.pdf"}],
                username_env="B_USER",
                password_env="B_PASS",
            )
        ]
    )
    (harness.handoff / "consume" / "person-a").unlink()
    harness.reload(config_text=config_ok)

    async def fail_stage(*_args: object, **_kwargs: object) -> object:
        raise CapacityExceeded("staging capacity exceeded")

    monkeypatch.setattr(harness.delivery, "stage_stream", fail_stage)
    capacity = await harness.runner.run_account("account-b")
    assert capacity.ok is False
    assert capacity.health == "error"
    assert capacity.failed == 1
    assert capacity.error_category == "capacity_exceeded"
    assert [path for path in _staging_files(harness) if path.parent.name == "account-b"] == []
    assert _consume_files(harness) == []

    async def permission_error(*_args: object, **_kwargs: object) -> object:
        raise StorageError("permission denied")

    harness.reload()
    monkeypatch.setattr(harness.delivery, "stage_stream", permission_error)
    denied = await harness.runner.run_account("account-b")
    assert denied.ok is False
    assert denied.health == "error"
    assert denied.failed == 1
    assert denied.error_category == "storage_error"
    assert _consume_files(harness) == []


async def test_test_account_lists_without_downloading_or_publishing(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [
                    {"remote_id": "doc-1", "filename": "a.pdf"},
                    {"remote_id": "doc-2", "filename": "b.pdf"},
                ],
            )
        ]
    )
    harness = harness_factory(config, env=ENV)
    summary = await harness.runner.test_account("account-a")
    assert summary.ok is True
    assert summary.listed == 2
    assert harness.store.document_counts("account-a") == {}
    assert _consume_files(harness) == []
    assert list(harness.handoff.rglob("*.staged")) == []
    assert list(harness.handoff.rglob("*.part")) == []


async def test_removed_account_preserves_ledger_and_refuses_reassignment(
    harness_factory: Callable[..., Harness],
) -> None:
    config = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [{"remote_id": "doc-1", "filename": "a.pdf"}],
            ),
            _account(
                "account-b",
                "person-b/fixture",
                [],
                username_env="B_USER",
                password_env="B_PASS",
            ),
        ]
    )
    harness = harness_factory(config, env=ENV)
    await harness.runner.run_account("account-a")
    await harness.runner.run_account("account-b")
    assert len(harness.store.list_accounts()) == 2

    only_a = config_yaml(
        [
            _account(
                "account-a",
                "person-a/fixture",
                [{"remote_id": "doc-1", "filename": "a.pdf"}],
            )
        ]
    )
    harness.reload(config_text=only_a)
    assert {record.account_id for record in harness.store.list_accounts()} == {
        "account-a",
        "account-b",
    }
    assert harness.store.document_counts("account-b") == {}

    reassigned = config_yaml(
        [
            _account(
                "account-a",
                "person-a/other",
                [{"remote_id": "doc-1", "filename": "a.pdf"}],
            )
        ]
    )
    harness.reload(config_text=reassigned)
    conflict = await harness.runner.run_account("account-a")
    assert conflict.ok is False
    assert conflict.status == "failed"
    assert conflict.health == "error"
    assert conflict.error_category == "state_conflict"
    record = harness.store.get_account("account-a")
    assert record is not None
    assert record.health == "error"
    assert record.last_error_category == "state_conflict"


async def test_os_permission_failure_does_not_escape_staging(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    from paperless_portal_fetcher.core.delivery import DeliveryManager

    handoff = tmp_path / "handoff"
    (handoff / "staging").mkdir(parents=True)
    (handoff / "consume").mkdir(parents=True)
    manager = DeliveryManager(handoff)
    account_dir = manager.account_staging_dir("account-a")
    account_dir.chmod(0o500)
    try:

        async def chunks() -> AsyncIterator[bytes]:
            yield b"data"

        with pytest.raises(StorageError):
            await manager.stage_stream("account-a", "doc_1", chunks(), max_bytes=100)
        assert list((handoff / "consume").rglob("*")) == []
    finally:
        account_dir.chmod(0o700)

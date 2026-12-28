# SPDX-License-Identifier: GPL-3.0-or-later
"""Runner handling of adapter-reported incomplete source coverage."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

from paperless_portal_fetcher.adapters.fixture import FixtureAdapter
from paperless_portal_fetcher.core.models import ListingIssue, PortalDocument
from paperless_portal_fetcher.core.registry import AdapterRegistry
from tests.helpers import MutableClock, config_yaml, create_harness

ENV = {"A_USER": "user", "A_PASS": "pass"}


class IncompleteAdapter(FixtureAdapter):
    adapter_id = "incomplete"
    description = "Returns sanitized incomplete coverage issues."
    required_secrets = ("username", "password")
    supported_content_types = ("application/pdf",)
    authentication_notes = "Synthetic incomplete-coverage test adapter."
    emit_documents = True

    @classmethod
    def settings_schema(cls) -> dict[str, object]:
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "emit_documents": {"type": "boolean", "default": True},
            },
        }

    async def authenticate(self) -> None:
        return None

    def list_documents(self) -> AsyncIterator[PortalDocument]:
        return self._list()

    async def _list(self) -> AsyncIterator[PortalDocument]:
        if bool(self.context.settings.get("emit_documents", True)):
            yield PortalDocument(
                remote_id="synthetic-doc-1",
                filename="opaque.pdf",
                content_type="application/pdf",
            )

    def listing_issues(self) -> tuple[ListingIssue, ...]:
        return (ListingIssue(source="mailbox", reason="unread", count=2),)

    async def download_document(self, document: PortalDocument) -> AsyncIterator[bytes]:
        from paperless_portal_fetcher.adapters.fixture.pdf import make_pdf

        payload = make_pdf("Synthetic incomplete coverage document")
        yield payload

    async def close(self) -> None:
        return None


async def test_listing_issues_make_run_partial_not_successful_empty(
    tmp_path: Path,
) -> None:
    class EmptyIncompleteAdapter(IncompleteAdapter):
        adapter_id = "incomplete_empty"

        async def _list(self) -> AsyncIterator[PortalDocument]:
            if self.context.account_id == "never":
                yield PortalDocument(remote_id="never", filename="never.pdf")

    registry = AdapterRegistry()
    registry.register(IncompleteAdapter)
    registry.register(EmptyIncompleteAdapter)
    clock = MutableClock(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    config = config_yaml(
        [
            {
                "id": "with-doc",
                "adapter": "incomplete",
                "output": "one/inbox",
                "secrets": {"username": "A_USER", "password": "A_PASS"},
                "settings": {},
            },
            {
                "id": "empty-with-issue",
                "adapter": "incomplete_empty",
                "output": "two/inbox",
                "secrets": {"username": "A_USER", "password": "A_PASS"},
                "settings": {},
            },
        ],
        defaults={"interval_seconds": 60},
    )
    harness = create_harness(
        tmp_path / "incomplete",
        config,
        env=ENV,
        clock=clock,
        registry=registry,
    )
    try:
        with_doc = await harness.runner.run_account("with-doc", manual=True)
        assert with_doc.status == "partial"
        assert with_doc.ok is False
        assert with_doc.listed == 1
        assert with_doc.handed_off == 1
        assert with_doc.incomplete_sources == (
            {"source": "mailbox", "reason": "unread", "count": 2},
        )
        assert with_doc.public_dict()["incomplete_sources"] == [
            {"source": "mailbox", "reason": "unread", "count": 2}
        ]
        record = harness.store.get_account("with-doc")
        assert record is not None
        assert record.last_outcome == "partial"
        assert record.last_incomplete_sources == (
            {"source": "mailbox", "reason": "unread", "count": 2},
        )
        assert record.last_outcome != "completed"

        empty_issue = await harness.runner.run_account("empty-with-issue", manual=True)
        assert empty_issue.status == "partial"
        assert empty_issue.ok is False
        assert empty_issue.listed == 0
        assert empty_issue.incomplete_sources == (
            {"source": "mailbox", "reason": "unread", "count": 2},
        )
        counts = harness.store.document_counts("empty-with-issue")
        assert counts == {}
    finally:
        harness.close()

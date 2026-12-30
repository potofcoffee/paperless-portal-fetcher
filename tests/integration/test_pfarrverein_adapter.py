# SPDX-License-Identifier: GPL-3.0-or-later
"""Synthetic-browser tests for the opt-in EVPV Pfarrverein adapter."""

from __future__ import annotations

import io
import json
import stat
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest

from paperless_portal_fetcher.adapters.fixture.pdf import make_pdf
from paperless_portal_fetcher.adapters.pfarrverein_wuerttemberg import (
    PfarrvereinWuerttembergAdapter,
)
from paperless_portal_fetcher.core.errors import (
    AuthenticationFailed,
    InvalidDocument,
    ProviderChanged,
    ReauthenticationRequired,
)
from paperless_portal_fetcher.core.logging import configure_logging, get_logger
from paperless_portal_fetcher.core.models import (
    AdapterContext,
    EnrollmentInteraction,
    SecretMap,
    TimeoutPolicy,
)
from paperless_portal_fetcher.core.registry import AdapterRegistry
from paperless_portal_fetcher.core.settings_schema import (
    freeze_object_mapping,
    validate_settings,
)
from tests.helpers import config_yaml, create_harness
from tests.pfarrverein_fixture import SyntheticPfarrvereinSite, SyntheticResponse

ENV = {
    "EVPV_A_USERNAME": "synthetic@example.invalid",
    "EVPV_A_PASSWORD": "synthetic-password",
    "EVPV_B_USERNAME": "synthetic@example.invalid",
    "EVPV_B_PASSWORD": "synthetic-password",
}


@dataclass
class ScriptedInteraction:
    secrets: list[str] = field(default_factory=list)
    confirms: list[bool] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)

    async def request_secret(self, label: str) -> str:
        self.prompts.append(label)
        return self.secrets.pop(0) if self.secrets else ""

    async def confirm(self, label: str) -> bool:
        self.prompts.append(label)
        return self.confirms.pop(0) if self.confirms else False


def _context(
    tmp_path: Path,
    *,
    settings: dict[str, object] | None = None,
    timeout_seconds: int = 5,
    max_document_bytes: int = 1_048_576,
    password: str = "synthetic-password",
    account_id: str = "pfarr-test",
) -> AdapterContext:
    validated = validate_settings(
        PfarrvereinWuerttembergAdapter.settings_schema(), dict(settings or {})
    )
    return AdapterContext(
        account_id=account_id,
        adapter_id="pfarrverein_wuerttemberg",
        settings=freeze_object_mapping(validated),
        secrets=SecretMap({"username": "synthetic@example.invalid", "password": password}),
        session_dir=tmp_path / "sessions" / account_id,
        logger=get_logger(
            "pfarr-test", account_id=account_id, adapter_id="pfarrverein_wuerttemberg"
        ),
        timeouts=TimeoutPolicy(
            request_timeout_seconds=timeout_seconds,
            max_document_bytes=max_document_bytes,
            max_attempts=1,
        ),
    )


def _adapter(
    context: AdapterContext, site: SyntheticPfarrvereinSite
) -> PfarrvereinWuerttembergAdapter:
    return PfarrvereinWuerttembergAdapter(context, network_hook=site.handle_route)


async def _enroll(adapter: PfarrvereinWuerttembergAdapter) -> None:
    interaction: EnrollmentInteraction = ScriptedInteraction()
    await adapter.enroll_interactive(interaction)


def _assert_no_browser_artifacts(session_dir: Path) -> None:
    for path in session_dir.rglob("*"):
        name = path.name.lower()
        assert "trace" not in name
        assert "screenshot" not in name
        assert "video" not in name
        assert not name.endswith(".har")


async def test_enrollment_session_restore_expiry_challenge_and_redirects(
    tmp_path: Path,
) -> None:
    site = SyntheticPfarrvereinSite()
    context = _context(tmp_path, settings={"sources": ["inbox"]})
    adapter = _adapter(context, site)
    await _enroll(adapter)
    assert site.login_posts == 1
    assert site.remember_selected is False
    assert site.recovery_hits == 0
    assert site.register_hits == 0
    assert site.message_opens == []
    assert site.attachment_downloads == []
    session_file = context.session_dir / "pfarrverein-session.json"
    assert session_file.exists()
    assert stat.S_IMODE(session_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(context.session_dir.stat().st_mode) == 0o700
    session_text = session_file.read_text(encoding="utf-8")
    assert "synthetic-password" not in session_text
    assert "synthetic@example.invalid" not in session_text
    assert list((context.session_dir / "downloads").iterdir()) == []
    _assert_no_browser_artifacts(context.session_dir)

    restored = _adapter(context, site)
    await restored.authenticate()
    assert site.login_posts == 1
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 2
    assert {issue.reason for issue in restored.listing_issues()} == {
        "unread",
        "ambiguous_message",
    }
    assert site.message_opens == ["MSG-READ"]
    assert "MSG-UNREAD" not in site.message_opens
    assert "MSG-AMBIG" not in site.message_opens
    bodies: list[bytes] = []
    for document in documents:
        bodies.append(b"".join([chunk async for chunk in restored.download_document(document)]))
    assert set(bodies) == {
        site.document_bytes["inbox-ATT-1"],
        site.document_bytes["inbox-ATT-2"],
    }
    assert set(site.attachment_downloads) == {"inbox-ATT-1", "inbox-ATT-2"}
    assert "inbox-UNREAD-ATT" not in site.attachment_downloads
    assert "inbox-AMBIG-ATT" not in site.attachment_downloads
    assert site.recovery_hits == 0
    assert site.register_hits == 0
    assert site.mutation_hits == []
    await restored.close()

    site.accept_session = False
    expired = _adapter(context, site)
    with pytest.raises(ReauthenticationRequired):
        await expired.authenticate()
    assert site.login_posts == 1
    await expired.close()

    invalid_site = SyntheticPfarrvereinSite()
    invalid_context = _context(
        tmp_path / "invalid",
        settings={"sources": ["inbox"]},
        password="wrong-password",
    )
    invalid = _adapter(invalid_context, invalid_site)
    with pytest.raises(AuthenticationFailed):
        await _enroll(invalid)
    assert invalid_site.login_posts == 1
    assert invalid_site.recovery_hits == 0
    assert invalid_site.register_hits == 0
    assert not (invalid_context.session_dir / "pfarrverein-session.json").exists()

    mfa_site = SyntheticPfarrvereinSite()
    mfa_site.mfa_after_credentials = True
    mfa_context = _context(tmp_path / "mfa", settings={"sources": ["inbox"]})
    mfa_adapter = _adapter(mfa_context, mfa_site)
    with pytest.raises(ReauthenticationRequired):
        await _enroll(mfa_adapter)
    assert mfa_site.login_posts == 1
    assert not (mfa_context.session_dir / "pfarrverein-session.json").exists()

    captcha_site = SyntheticPfarrvereinSite()
    captcha_site.challenge_on_login = True
    captcha_context = _context(tmp_path / "captcha", settings={"sources": ["inbox"]})
    captcha_adapter = _adapter(captcha_context, captcha_site)
    with pytest.raises(ReauthenticationRequired):
        await _enroll(captcha_adapter)
    assert captcha_site.login_posts == 0

    redirect_site = SyntheticPfarrvereinSite()
    redirect_context = _context(tmp_path / "redirect", settings={"sources": ["inbox"]})
    redirect_adapter = _adapter(redirect_context, redirect_site)
    await _enroll(redirect_adapter)
    redirect_site.redirect_to_external = True
    redirect_restored = _adapter(redirect_context, redirect_site)
    with pytest.raises(ProviderChanged):
        await redirect_restored.authenticate()
    await redirect_restored.close()


async def test_inbox_filters_pagination_cycles_badge_and_unresolved_attachments(
    tmp_path: Path,
) -> None:
    site = SyntheticPfarrvereinSite()
    site.badge_override = 7
    site.include_unresolved_message = True
    context = _context(tmp_path, settings={"sources": ["inbox"]})
    adapter = _adapter(context, site)
    await _enroll(adapter)
    await adapter.close()

    restored = _adapter(context, site)
    await restored.authenticate()
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 2
    issue_set = {(issue.source, issue.reason, issue.count) for issue in restored.listing_issues()}
    assert ("inbox", "count_mismatch", 1) in issue_set
    assert ("inbox", "unresolved_attachment_identity", 1) in issue_set
    assert ("inbox", "unread", 1) in issue_set
    assert ("inbox", "ambiguous_message", 1) in issue_set
    assert site.message_opens == ["MSG-READ", "MSG-UNRESOLVED"]
    assert "MSG-UNREAD" not in site.message_opens
    assert "MSG-AMBIG" not in site.message_opens
    await restored.close()

    site.badge_override = None
    site.include_unresolved_message = False
    site.mailbox_pagination_mode = "pages"
    pages_adapter = _adapter(context, site)
    await pages_adapter.authenticate()
    pages_docs = [document async for document in pages_adapter.list_documents()]
    assert len(pages_docs) == 2
    assert "MSG-UNREAD" not in site.message_opens
    assert "MSG-AMBIG" not in site.message_opens
    await pages_adapter.close()

    site.mailbox_pagination_mode = "cycle"
    opened_before = list(site.message_opens)
    cycle_adapter = _adapter(context, site)
    await cycle_adapter.authenticate()
    with pytest.raises(ProviderChanged):
        _ = [document async for document in cycle_adapter.list_documents()]
    assert site.message_opens == opened_before
    await cycle_adapter.close()

    drift_site = SyntheticPfarrvereinSite()
    drift_site.mailbox_layout_drift = True
    drift_context = _context(
        tmp_path / "drift",
        settings={"sources": ["inbox"]},
        timeout_seconds=1,
    )
    drift_adapter = _adapter(drift_context, drift_site)
    await _enroll(drift_adapter)
    await drift_adapter.close()
    drift_restored = _adapter(drift_context, drift_site)
    await drift_restored.authenticate()
    with pytest.raises(ProviderChanged):
        _ = [document async for document in drift_restored.list_documents()]
    await drift_restored.close()


async def test_disabled_sources_and_archive_are_respected(tmp_path: Path) -> None:
    site = SyntheticPfarrvereinSite()
    site.include_unread_rows = False
    site.include_ambiguous_rows = False
    context = _context(tmp_path, settings={"sources": ["inbox"]})
    adapter = _adapter(context, site)
    await _enroll(adapter)
    await adapter.close()
    restored = _adapter(context, site)
    await restored.authenticate()
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 2
    assert site.disease_detail_opens == []
    assert site.disease_downloads == []
    assert site.archive_hits == 0
    assert restored.listing_issues() == ()
    await restored.close()

    archive_site = SyntheticPfarrvereinSite()
    archive_context = _context(tmp_path / "archive", settings={"sources": ["archive"]})
    archive_adapter = _adapter(archive_context, archive_site)
    await _enroll(archive_adapter)
    await archive_adapter.close()
    archive_restored = _adapter(archive_context, archive_site)
    await archive_restored.authenticate()
    assert [document async for document in archive_restored.list_documents()] == []
    assert archive_site.archive_hits == 0
    assert {(issue.source, issue.reason) for issue in archive_restored.listing_issues()} == {
        ("archive", "unverified_path")
    }
    await archive_restored.close()


async def test_personal_downloads_selectors_detail_generation_and_missing_sections(
    tmp_path: Path,
) -> None:
    site = SyntheticPfarrvereinSite()
    site.annual_documents = {
        "2024": ["parish_aid", "parish_soc_disease_aid"],
        "2023": ["parish_aid"],
        "2022": [],
    }
    site.expense_documents = {"2024": ["benev_soc"], "2023": ["benev_soc"]}
    site.detail_certificate_types = {"parish_aid"}
    context = _context(tmp_path, settings={"sources": ["personal_downloads"]})
    adapter = _adapter(context, site)
    await _enroll(adapter)
    await adapter.close()

    restored = _adapter(context, site)
    await restored.authenticate()
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 5
    assert restored.listing_issues() == ()
    downloaded: set[bytes] = set()
    for document in documents:
        downloaded.add(b"".join([chunk async for chunk in restored.download_document(document)]))
    expected_keys = {
        "annual-2024-parish_aid",
        "annual-2024-parish_soc_disease_aid",
        "annual-2023-parish_aid",
        "annual-2024-benev_soc",
        "annual-2023-benev_soc",
    }
    assert set(site.annual_downloads) == expected_keys
    assert {site.document_bytes[key] for key in expected_keys} == downloaded
    assert site.generation_hits == []
    assert site.mutation_hits == []
    await restored.close()

    site.missing_expense_section = True
    partial_adapter = _adapter(context, site)
    await partial_adapter.authenticate()
    partial_docs = [document async for document in partial_adapter.list_documents()]
    assert len(partial_docs) == 3
    assert {(issue.source, issue.reason) for issue in partial_adapter.listing_issues()} == {
        ("personal_downloads", "missing_section")
    }
    await partial_adapter.close()

    site.missing_annual_section = True
    broken_adapter = _adapter(context, site)
    await broken_adapter.authenticate()
    with pytest.raises(ProviderChanged):
        _ = [document async for document in broken_adapter.list_documents()]
    await broken_adapter.close()


async def test_invalid_downloads_and_cancellation_cleanup(tmp_path: Path) -> None:
    site = SyntheticPfarrvereinSite()
    site.mailbox_pagination_mode = "filter"
    site.include_unread_rows = False
    site.include_ambiguous_rows = False
    context = _context(
        tmp_path,
        settings={"sources": ["inbox"]},
        max_document_bytes=1024,
    )
    adapter = _adapter(context, site)
    await _enroll(adapter)
    await adapter.close()
    restored = _adapter(context, site)
    await restored.authenticate()
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 2
    document = documents[0]

    invalid_headers = {
        "Content-Type": "application/pdf",
        "Content-Disposition": 'attachment; filename="synthetic.pdf"',
    }
    for body in (
        b"<html>login</html>",
        make_pdf("truncated")[:50],
        b"",
        b"%PDF-1.4\n" + b"x" * 2048 + b"\n%%EOF\n",
    ):
        site.download_overrides["inbox-ATT-1"] = SyntheticResponse(
            headers=invalid_headers, body=body
        )
        with pytest.raises(InvalidDocument):
            _ = [chunk async for chunk in restored.download_document(document)]

    site.download_overrides.pop("inbox-ATT-1")
    iterator = cast(AsyncGenerator[bytes, None], restored.download_document(document))
    first_chunk = await iterator.__anext__()
    assert first_chunk.startswith(b"%PDF-")
    assert list((context.session_dir / "downloads").iterdir())
    await iterator.aclose()
    assert list((context.session_dir / "downloads").iterdir()) == []
    await restored.close()
    _assert_no_browser_artifacts(context.session_dir)


async def test_disease_aid_late_decisions_multiple_files_and_exclusions(
    tmp_path: Path,
) -> None:
    site = SyntheticPfarrvereinSite()
    site.applications_pagination_mode = "filter"
    context = _context(tmp_path, settings={"sources": ["disease_aid"]})
    adapter = _adapter(context, site)
    await _enroll(adapter)
    await adapter.close()

    restored = _adapter(context, site)
    await restored.authenticate()
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 2
    assert restored.listing_issues() == ()
    downloaded: dict[bytes, bytes] = {}
    for document in documents:
        downloaded[document.remote_id.encode()] = b"".join(
            [chunk async for chunk in restored.download_document(document)]
        )
    assert set(downloaded.values()) == {
        site.document_bytes["disease-APP-1-bescheid"],
        site.document_bytes["disease-APP-1-WA-1"],
    }
    assert set(site.disease_downloads) == {
        "disease-APP-1-bescheid",
        "disease-APP-1-WA-1",
    }
    assert "disease-APP-1-UPLOAD-1" not in site.disease_downloads
    assert site.mutation_hits == []
    await restored.close()

    site.app2_has_decision = True
    late = _adapter(context, site)
    await late.authenticate()
    late_docs = [document async for document in late.list_documents()]
    assert len(late_docs) == 3
    late_bytes = {
        b"".join([chunk async for chunk in late.download_document(document)])
        for document in late_docs
    }
    assert site.document_bytes["disease-APP-2-bescheid"] in late_bytes
    await late.close()

    site.app2_has_decision = False
    site.applications_pagination_mode = "cycle"
    cycle = _adapter(context, site)
    await cycle.authenticate()
    with pytest.raises(ProviderChanged):
        _ = [document async for document in cycle.list_documents()]
    await cycle.close()

    site.applications_pagination_mode = "filter"
    site.applications_empty = True
    empty = _adapter(context, site)
    await empty.authenticate()
    assert [document async for document in empty.list_documents()] == []
    assert empty.listing_issues() == ()
    await empty.close()

    site.applications_empty = False
    site.applications_layout_drift = True
    drift_context = _context(
        tmp_path / "apps-drift",
        settings={"sources": ["disease_aid"]},
        timeout_seconds=1,
    )
    drift_site = SyntheticPfarrvereinSite()
    drift_site.applications_layout_drift = True
    drift_adapter = _adapter(drift_context, drift_site)
    await _enroll(drift_adapter)
    await drift_adapter.close()
    drift_restored = _adapter(drift_context, drift_site)
    await drift_restored.authenticate()
    with pytest.raises(ProviderChanged):
        _ = [document async for document in drift_restored.list_documents()]
    await drift_restored.close()


async def test_document_center_identity_exclusions_empty_and_layout(
    tmp_path: Path,
) -> None:
    site = SyntheticPfarrvereinSite()
    site.document_center_include_unresolved = True
    site.document_center_include_excluded = True
    context = _context(tmp_path, settings={"sources": ["document_center"]})
    adapter = _adapter(context, site)
    await _enroll(adapter)
    await adapter.close()
    restored = _adapter(context, site)
    await restored.authenticate()
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 1
    assert {(issue.source, issue.reason) for issue in restored.listing_issues()} == {
        ("document_center", "unresolved_identity")
    }
    body = b"".join([chunk async for chunk in restored.download_document(documents[0])])
    assert body == site.document_bytes["docfile-PROV-FILE-123"]
    assert site.document_center_downloads == ["docfile-PROV-FILE-123"]
    assert site.mutation_hits == []
    await restored.close()

    site.document_center_empty = True
    empty = _adapter(context, site)
    await empty.authenticate()
    assert [document async for document in empty.list_documents()] == []
    assert empty.listing_issues() == ()
    await empty.close()

    site.document_center_empty = False
    site.document_center_layout_drift = True
    drift_context = _context(
        tmp_path / "doc-drift",
        settings={"sources": ["document_center"]},
        timeout_seconds=1,
    )
    drift_site = SyntheticPfarrvereinSite()
    drift_site.document_center_layout_drift = True
    drift_adapter = _adapter(drift_context, drift_site)
    await _enroll(drift_adapter)
    await drift_adapter.close()
    drift_restored = _adapter(drift_context, drift_site)
    await drift_restored.authenticate()
    with pytest.raises(ProviderChanged):
        _ = [document async for document in drift_restored.list_documents()]
    await drift_restored.close()


def _registry_for_site(site: SyntheticPfarrvereinSite) -> AdapterRegistry:
    class SiteAdapter(PfarrvereinWuerttembergAdapter):
        def __init__(self, context: AdapterContext) -> None:
            super().__init__(context, network_hook=site.handle_route)

    registry = AdapterRegistry()
    registry.register(SiteAdapter)
    return registry


async def test_full_pfarrverein_pipeline_alias_test_account_late_decision_and_restart(
    tmp_path: Path,
) -> None:
    site = SyntheticPfarrvereinSite()
    site.include_unread_rows = False
    site.include_ambiguous_rows = False
    site.document_center_include_unresolved = False
    site.annual_documents = {"2024": ["benev_soc"], "2023": []}
    site.expense_documents = {"2024": []}
    site.detail_certificate_types = set()
    site.document_bytes["disease-APP-1-bescheid"] = site.document_bytes["inbox-ATT-1"]
    config_text = config_yaml(
        [
            {
                "id": "pfarr-a",
                "adapter": "pfarrverein_wuerttemberg",
                "output": "person-a/pfarrverein",
                "secrets": {"username": "EVPV_A_USERNAME", "password": "EVPV_A_PASSWORD"},
                "settings": {
                    "sources": ["inbox", "personal_downloads", "disease_aid", "document_center"]
                },
            }
        ],
        defaults={"interval_seconds": 60, "request_timeout_seconds": 5},
    )
    harness = create_harness(
        tmp_path / "pipeline",
        config_text,
        env=ENV,
        registry=_registry_for_site(site),
    )
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    try:
        interaction: EnrollmentInteraction = ScriptedInteraction()
        enrollment = await harness.runner.enroll_account("pfarr-a", interaction)
        assert enrollment.ok is True
        assert enrollment.status == "completed"
        assert site.login_posts == 1
        assert site.attachment_downloads == []
        assert site.annual_downloads == []
        assert site.disease_downloads == []
        assert site.document_center_downloads == []

        # test-account lists without downloading or publishing and reserves a slot.
        tested = await harness.runner.test_account("pfarr-a")
        assert tested.ok is True
        assert tested.status == "completed"
        assert tested.listed == 6
        consume = harness.handoff / "consume"
        assert list(consume.rglob("*.pdf")) == []
        assert site.attachment_downloads == []
        assert site.annual_downloads == []
        assert site.disease_downloads == []
        assert site.document_center_downloads == []

        harness.clock.advance(86_400)
        first = await harness.runner.run_account("pfarr-a", manual=True)
        assert first.ok is True
        assert first.status == "completed"
        assert first.listed == 6
        assert first.handed_off == 5
        assert first.duplicates == 1
        files = sorted(consume.rglob("*.pdf"))
        assert len(files) == 5
        assert set(harness.store.document_counts("pfarr-a").items()) == {
            ("handed_off", 5),
            ("duplicate_alias", 1),
        }

        skipped = await harness.runner.run_account("pfarr-a", manual=True)
        assert skipped.status == "skipped"
        assert skipped.skip_reason == "minimum_interval"

        harness.clock.advance(86_400)
        site.app2_has_decision = True
        harness.reload()
        late = await harness.runner.run_account("pfarr-a", manual=True)
        assert late.ok is True
        assert late.status == "completed"
        assert late.listed == 7
        assert late.handed_off == 1
        assert late.skipped == 6
        assert len(list(consume.rglob("*.pdf"))) == 6
        assert site.login_posts == 1

        # No provider revision is available; changed bytes under unchanged
        # identity are not detected without a future explicit recheck mode.
        harness.clock.advance(86_400)
        original_bytes = site.document_bytes["docfile-PROV-FILE-123"]
        site.document_bytes["docfile-PROV-FILE-123"] = make_pdf(
            "Changed bytes under unchanged document center identity"
        )
        harness.reload()
        unchanged = await harness.runner.run_account("pfarr-a", manual=True)
        assert unchanged.status == "completed"
        assert unchanged.listed == 7
        assert unchanged.skipped == 7
        assert unchanged.handed_off == 0
        assert len(list(consume.rglob("*.pdf"))) == 6
        assert original_bytes in {path.read_bytes() for path in consume.rglob("*.pdf")}
        assert site.recovery_hits == 0
        assert site.register_hits == 0
        assert site.mutation_hits == []
        assert site.generation_hits == []

        log_text = stream.getvalue()
        for canary in [
            "synthetic-password",
            "synthetic@example.invalid",
            "Mitgliedsbescheinigung",
            "Widerspruchsbescheid",
            "Jahresbescheinigung",
            "MSG-READ",
            "APP-1",
            "PROV-FILE-123",
            "pfarrverein-session",
        ]:
            assert canary not in log_text
        for line in log_text.splitlines():
            json.loads(line)
    finally:
        harness.close()


async def test_duplicate_inbox_application_references_resolve_once(
    tmp_path: Path,
) -> None:
    site = SyntheticPfarrvereinSite()
    site.include_unread_rows = False
    site.include_ambiguous_rows = False
    context = _context(
        tmp_path,
        settings={"sources": ["inbox", "disease_aid"]},
    )
    adapter = _adapter(context, site)
    await _enroll(adapter)
    await adapter.close()
    restored = _adapter(context, site)
    await restored.authenticate()
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 4
    assert len({document.remote_id for document in documents}) == 4
    # The inbox message contains a cross-link to APP-1; only the canonical
    # application source contributes the decision document.
    assert set(site.disease_downloads) == set()
    request_ids = {document.remote_id for document in documents}
    assert len(request_ids) == 4
    restored_ids: set[str] = set()
    await restored.close()
    again = _adapter(context, site)
    await again.authenticate()
    second = [document async for document in again.list_documents()]
    restored_ids = {document.remote_id for document in second}
    assert restored_ids == request_ids
    await again.close()


async def test_full_pfarrverein_pipeline_cross_account_isolation(
    tmp_path: Path,
) -> None:
    site = SyntheticPfarrvereinSite()
    site.include_unread_rows = False
    site.include_ambiguous_rows = False
    config_text = config_yaml(
        [
            {
                "id": "pfarr-a",
                "adapter": "pfarrverein_wuerttemberg",
                "output": "person-a/pfarrverein",
                "secrets": {"username": "EVPV_A_USERNAME", "password": "EVPV_A_PASSWORD"},
                "settings": {"sources": ["inbox"]},
            },
            {
                "id": "pfarr-b",
                "adapter": "pfarrverein_wuerttemberg",
                "output": "person-b/pfarrverein",
                "secrets": {"username": "EVPV_B_USERNAME", "password": "EVPV_B_PASSWORD"},
                "settings": {"sources": ["inbox"]},
            },
        ],
        defaults={"interval_seconds": 60, "request_timeout_seconds": 5},
    )
    harness = create_harness(
        tmp_path / "accounts",
        config_text,
        env=ENV,
        registry=_registry_for_site(site),
    )
    try:
        for account_id in ("pfarr-a", "pfarr-b"):
            interaction: EnrollmentInteraction = ScriptedInteraction()
            assert (await harness.runner.enroll_account(account_id, interaction)).ok
        assert site.login_posts == 2
        first = await harness.runner.run_account("pfarr-a", manual=True)
        second = await harness.runner.run_account("pfarr-b", manual=True)
        assert first.handed_off == 2
        assert second.handed_off == 2
        files_a = sorted((harness.handoff / "consume" / "person-a" / "pfarrverein").glob("*.pdf"))
        files_b = sorted((harness.handoff / "consume" / "person-b" / "pfarrverein").glob("*.pdf"))
        assert len(files_a) == 2
        assert len(files_b) == 2
        assert {path.read_bytes() for path in files_a} == {path.read_bytes() for path in files_b}
        assert {path.name for path in files_a} != {path.name for path in files_b}
        assert files_a[0] != files_b[0]
        session_a = harness.data_dir / "sessions" / "pfarr-a" / "pfarrverein-session.json"
        session_b = harness.data_dir / "sessions" / "pfarr-b" / "pfarrverein-session.json"
        assert session_a.exists() and session_b.exists()
        assert session_a != session_b
        assert harness.store.document_counts("pfarr-a") == {"handed_off": 2}
        assert harness.store.document_counts("pfarr-b") == {"handed_off": 2}
    finally:
        harness.close()

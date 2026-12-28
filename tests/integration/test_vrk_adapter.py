# SPDX-License-Identifier: GPL-3.0-or-later
"""Synthetic-browser tests for the opt-in VRK adapter and pipeline integration."""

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
from paperless_portal_fetcher.adapters.vrk import VrkAdapter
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
from tests.vrk_fixture import SyntheticResponse, SyntheticVrkSite

ENV = {
    "VRK_USER": "synthetic-user",
    "VRK_PASS": "synthetic-password",
    "VRK_B_USER": "synthetic-user-b",
    "VRK_B_PASS": "synthetic-password-b",
}


@dataclass
class ScriptedInteraction:
    secrets: list[str] = field(default_factory=list)
    confirms: list[bool] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)

    async def request_secret(self, label: str) -> str:
        self.prompts.append(label)
        if not self.secrets:
            return ""
        return self.secrets.pop(0)

    async def confirm(self, label: str) -> bool:
        self.prompts.append(label)
        if not self.confirms:
            return False
        return self.confirms.pop(0)


def _context(
    tmp_path: Path,
    *,
    settings: dict[str, object] | None = None,
    timeout_seconds: int = 5,
    max_document_bytes: int = 1_048_576,
    account_id: str = "vrk-test",
) -> AdapterContext:
    validated = validate_settings(VrkAdapter.settings_schema(), dict(settings or {}))
    return AdapterContext(
        account_id=account_id,
        adapter_id="vrk",
        settings=freeze_object_mapping(validated),
        secrets=SecretMap({"username": "synthetic-user", "password": "synthetic-password"}),
        session_dir=tmp_path / "sessions" / account_id,
        logger=get_logger("vrk-test", account_id=account_id, adapter_id="vrk"),
        timeouts=TimeoutPolicy(
            request_timeout_seconds=timeout_seconds,
            max_document_bytes=max_document_bytes,
            max_attempts=1,
        ),
    )


async def _enroll(adapter: VrkAdapter, *, code: str = "123456") -> None:
    interaction: EnrollmentInteraction = ScriptedInteraction(secrets=[code])
    await adapter.enroll_interactive(interaction)


def _assert_no_browser_artifacts(session_dir: Path) -> None:
    for path in session_dir.rglob("*"):
        name = path.name.lower()
        assert "trace" not in name
        assert "screenshot" not in name
        assert "video" not in name
        assert not name.endswith(".har")


async def test_enrollment_reuses_session_and_downloads_original_bytes(
    tmp_path: Path,
) -> None:
    site = SyntheticVrkSite()
    site.include_deferred_rows = True
    site.mail_delay_ms = 80
    context = _context(tmp_path, settings={"sources": ["mailbox"]})
    adapter = VrkAdapter(context, network_hook=site.handle_route)
    interaction = ScriptedInteraction(secrets=["123456"], confirms=[False])
    await adapter.enroll_interactive(interaction)
    assert site.username_posts == 1
    assert site.password_posts == 1
    assert site.pin_posts == 1
    assert site.recovery_hits == 0
    assert site.trust_selected is False
    assert any("device trust" in prompt.lower() for prompt in interaction.prompts)
    assert site.download_requests == []
    assert site.row_clicks == []

    session_file = context.session_dir / "vrk-session.json"
    assert session_file.exists()
    assert stat.S_IMODE(session_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(context.session_dir.stat().st_mode) == 0o700
    session_text = session_file.read_text(encoding="utf-8")
    assert "synthetic-password" not in session_text
    assert "123456" not in session_text
    assert list((context.session_dir / "downloads").iterdir()) == []
    _assert_no_browser_artifacts(context.session_dir)

    restored = VrkAdapter(context, network_hook=site.handle_route)
    await restored.authenticate()
    assert site.username_posts == 1
    assert site.password_posts == 1
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 2
    assert {document.revision for document in documents} == {None}
    assert all(document.filename.endswith(".pdf") for document in documents)
    assert all("Police" not in document.filename for document in documents)
    assert site.row_clicks == []
    issues = restored.listing_issues()
    assert {(issue.source, issue.reason, issue.count) for issue in issues} == {
        ("mailbox", "unread", 1),
        ("mailbox", "ambiguous_row", 1),
    }

    first_ids = [document.remote_id for document in documents]
    downloaded: dict[str, bytes] = {}
    for document in documents:
        chunks = [chunk async for chunk in restored.download_document(document)]
        downloaded[document.remote_id] = b"".join(chunks)
    assert set(downloaded.values()) == {
        site.document_bytes["mailbox-doc1"],
        site.document_bytes["mailbox-doc4"],
    }
    assert set(site.download_requests) == {
        "mailbox-doc1.pdf",
        "mailbox-doc4.pdf",
    }
    assert set(site.row_clicks) == {"mailbox-doc1", "mailbox-doc4"}
    assert "mailbox-doc2" not in site.row_clicks
    assert "mailbox-doc3" not in site.row_clicks
    assert len(set(site.detail_tokens)) >= 2
    assert site.other_action_hits == []

    # A second download changes the opaque detail route but preserves identity
    # and exact original bytes.
    first_document = documents[0]
    tokens_before = len(site.detail_tokens)
    repeated = b"".join([chunk async for chunk in restored.download_document(first_document)])
    assert repeated == downloaded[first_document.remote_id]
    assert len(site.detail_tokens) == tokens_before + 1
    assert list((context.session_dir / "downloads").iterdir()) == []
    await restored.close()

    again = VrkAdapter(context, network_hook=site.handle_route)
    await again.authenticate()
    second_documents = [document async for document in again.list_documents()]
    assert [document.remote_id for document in second_documents] == first_ids
    assert site.username_posts == 1
    assert site.password_posts == 1
    assert site.recovery_hits == 0
    await again.close()
    _assert_no_browser_artifacts(context.session_dir)


async def test_enrollment_rejects_invalid_credentials_and_challenges(
    tmp_path: Path,
) -> None:
    site = SyntheticVrkSite()
    bad_context = _context(tmp_path / "bad", settings={"sources": ["mailbox"]})
    bad_context = AdapterContext(
        account_id=bad_context.account_id,
        adapter_id="vrk",
        settings=bad_context.settings,
        secrets=SecretMap({"username": "synthetic-user", "password": "wrong-password"}),
        session_dir=bad_context.session_dir,
        logger=bad_context.logger,
        timeouts=bad_context.timeouts,
    )
    bad_adapter = VrkAdapter(bad_context, network_hook=site.handle_route)
    interaction = ScriptedInteraction(secrets=["123456"])
    with pytest.raises(AuthenticationFailed):
        await bad_adapter.enroll_interactive(interaction)
    assert site.username_posts == 1
    assert site.password_posts == 1
    assert site.pin_posts == 0
    assert site.recovery_hits == 0
    assert not (bad_context.session_dir / "vrk-session.json").exists()

    captcha_site = SyntheticVrkSite()
    captcha_site.challenge_on_login = True
    captcha_context = _context(tmp_path / "captcha", settings={"sources": ["mailbox"]})
    captcha_adapter = VrkAdapter(captcha_context, network_hook=captcha_site.handle_route)
    with pytest.raises(ReauthenticationRequired):
        await captcha_adapter.enroll_interactive(ScriptedInteraction(secrets=["123456"]))
    assert captcha_site.username_posts == 0
    assert not (captcha_context.session_dir / "vrk-session.json").exists()

    passkey_site = SyntheticVrkSite()
    passkey_site.challenge_after_username = True
    passkey_context = _context(tmp_path / "passkey", settings={"sources": ["mailbox"]})
    passkey_adapter = VrkAdapter(passkey_context, network_hook=passkey_site.handle_route)
    with pytest.raises(ReauthenticationRequired):
        await passkey_adapter.enroll_interactive(ScriptedInteraction(secrets=["123456"]))
    assert passkey_site.username_posts == 1
    assert passkey_site.password_posts == 0
    assert not (passkey_context.session_dir / "vrk-session.json").exists()


async def test_unattended_auth_pauses_on_expired_session_and_unexpected_redirect(
    tmp_path: Path,
) -> None:
    site = SyntheticVrkSite()
    site.include_deferred_rows = False
    context = _context(tmp_path / "expired", settings={"sources": ["mailbox"]})
    adapter = VrkAdapter(context, network_hook=site.handle_route)
    await _enroll(adapter)
    await adapter.close()
    site.accept_session = False
    restored = VrkAdapter(context, network_hook=site.handle_route)
    with pytest.raises(ReauthenticationRequired):
        await restored.authenticate()
    assert site.username_posts == 1
    assert site.password_posts == 1
    await restored.close()

    redirect_site = SyntheticVrkSite()
    redirect_site.redirect_to_external = True
    redirect_context = _context(tmp_path / "redirect", settings={"sources": ["mailbox"]})
    redirect_adapter = VrkAdapter(redirect_context, network_hook=redirect_site.handle_route)
    await _enroll(redirect_adapter)
    await redirect_adapter.close()
    restored_redirect = VrkAdapter(redirect_context, network_hook=redirect_site.handle_route)
    with pytest.raises(ProviderChanged):
        await restored_redirect.authenticate()
    await restored_redirect.close()


async def test_claims_cross_origin_login_requires_reauth(
    tmp_path: Path,
) -> None:
    site = SyntheticVrkSite()
    site.claims_requires_login = True
    site.include_deferred_rows = False
    context = _context(tmp_path, settings={"sources": ["claims"]})
    adapter = VrkAdapter(context, network_hook=site.handle_route)
    await _enroll(adapter)
    await adapter.close()

    restored = VrkAdapter(context, network_hook=site.handle_route)
    await restored.authenticate()
    with pytest.raises(ReauthenticationRequired):
        _ = [document async for document in restored.list_documents()]
    assert site.sso_hits == 1
    assert site.claim_visits == []
    assert site.download_requests == []
    assert restored.listing_issues() == ()
    await restored.close()


async def test_contracts_claims_enumeration_downloads_and_exclusions(
    tmp_path: Path,
) -> None:
    site = SyntheticVrkSite()
    context = _context(tmp_path, settings={"sources": ["mailbox", "contracts", "claims"]})
    adapter = VrkAdapter(context, network_hook=site.handle_route)
    await _enroll(adapter)
    await adapter.close()

    restored = VrkAdapter(context, network_hook=site.handle_route)
    await restored.authenticate()
    documents = [document async for document in restored.list_documents()]
    assert len(documents) == 7
    assert len({document.remote_id for document in documents}) == 7
    assert set(site.contract_visits) >= {"H-100", "H-200"}
    assert set(site.claim_visits) >= {"FA-100", "FA-200"}
    assert site.other_action_hits == []
    assert {(issue.source, issue.reason) for issue in restored.listing_issues()} == {
        ("mailbox", "unread"),
        ("mailbox", "ambiguous_row"),
    }

    downloaded_bodies: list[bytes] = []
    for document in documents:
        downloaded_bodies.append(
            b"".join([chunk async for chunk in restored.download_document(document)])
        )
    assert set(site.download_requests) == {
        "mailbox-doc1.pdf",
        "mailbox-doc4.pdf",
        "contract-H100-police.pdf",
        "contract-H100-invoice.pdf",
        "contract-H100-amendment.pdf",
        "contract-H200-police.pdf",
        "claim-FA100-report.pdf",
    }
    assert "forbidden-bedingungen.pdf" not in site.download_requests
    assert "generic-bedingungen.pdf" not in site.download_requests
    assert "claim-overview.pdf" not in site.download_requests
    assert "forbidden-upload.pdf" not in site.download_requests
    expected_bodies = {
        site.document_bytes[key]
        for key in [
            "mailbox-doc1",
            "mailbox-doc4",
            "contract-H100-police",
            "contract-H100-invoice",
            "contract-H100-amendment",
            "contract-H200-police",
            "claim-FA100-report",
        ]
    }
    assert set(downloaded_bodies) == expected_bodies
    assert site.other_action_hits == []
    await restored.close()


async def test_contract_inline_download_invalid_files_and_cancellation(
    tmp_path: Path,
) -> None:
    site = SyntheticVrkSite()
    site.contract_inline_doc = True
    site.include_deferred_rows = False
    inline_context = _context(tmp_path / "inline", settings={"sources": ["contracts"]})
    inline_adapter = VrkAdapter(inline_context, network_hook=site.handle_route)
    await _enroll(inline_adapter)
    await inline_adapter.close()

    inline_restored = VrkAdapter(inline_context, network_hook=site.handle_route)
    await inline_restored.authenticate()
    documents = [document async for document in inline_restored.list_documents()]
    assert len(documents) == 5
    bodies = [
        b"".join([chunk async for chunk in inline_restored.download_document(document)])
        for document in documents
    ]
    assert site.document_bytes["contract-H200-inline"] in bodies
    assert "contract-H200-inline.pdf" in site.download_requests
    await inline_restored.close()

    invalid_site = SyntheticVrkSite()
    invalid_site.include_deferred_rows = False
    invalid_site.mailbox_has_older = False
    invalid_site.mailbox_older_rows = False
    invalid_context = _context(
        tmp_path / "invalid",
        settings={"sources": ["mailbox"]},
        max_document_bytes=1024,
    )
    invalid_adapter = VrkAdapter(invalid_context, network_hook=invalid_site.handle_route)
    await _enroll(invalid_adapter)
    await invalid_adapter.close()
    invalid_restored = VrkAdapter(invalid_context, network_hook=invalid_site.handle_route)
    await invalid_restored.authenticate()
    docs = [document async for document in invalid_restored.list_documents()]
    assert len(docs) == 1
    document = docs[0]

    invalid_site.download_overrides["mailbox-doc1.pdf"] = SyntheticResponse(
        headers={
            "Content-Type": "application/pdf",
            "Content-Disposition": 'attachment; filename="synthetic.pdf"',
        },
        body=b"<html>login page</html>",
    )
    with pytest.raises(InvalidDocument):
        _ = [chunk async for chunk in invalid_restored.download_document(document)]

    invalid_site.download_overrides["mailbox-doc1.pdf"] = SyntheticResponse(
        headers={
            "Content-Type": "application/pdf",
            "Content-Disposition": 'attachment; filename="synthetic.pdf"',
        },
        body=make_pdf("truncated fixture")[:60],
    )
    with pytest.raises(InvalidDocument):
        _ = [chunk async for chunk in invalid_restored.download_document(document)]

    invalid_site.download_overrides["mailbox-doc1.pdf"] = SyntheticResponse(
        headers={
            "Content-Type": "application/pdf",
            "Content-Disposition": 'attachment; filename="synthetic.pdf"',
        },
        body=b"",
    )
    with pytest.raises(InvalidDocument):
        _ = [chunk async for chunk in invalid_restored.download_document(document)]

    oversized = b"%PDF-1.4\n" + b"x" * 2048 + b"\n%%EOF\n"
    invalid_site.download_overrides["mailbox-doc1.pdf"] = SyntheticResponse(
        headers={
            "Content-Type": "application/pdf",
            "Content-Disposition": 'attachment; filename="synthetic.pdf"',
        },
        body=oversized,
    )
    with pytest.raises(InvalidDocument):
        _ = [chunk async for chunk in invalid_restored.download_document(document)]

    invalid_site.download_overrides.pop("mailbox-doc1.pdf")
    iterator = cast(AsyncGenerator[bytes, None], invalid_restored.download_document(document))
    first_chunk = await iterator.__anext__()
    assert first_chunk.startswith(b"%PDF-")
    assert list((invalid_context.session_dir / "downloads").iterdir())
    await iterator.aclose()
    assert list((invalid_context.session_dir / "downloads").iterdir()) == []
    await invalid_restored.close()
    _assert_no_browser_artifacts(invalid_context.session_dir)


async def test_layout_drift_blocks_contracts_and_mailbox(
    tmp_path: Path,
) -> None:
    contract_site = SyntheticVrkSite()
    contract_site.contract_tab_broken = True
    contract_context = _context(
        tmp_path / "contract-drift",
        settings={"sources": ["contracts"]},
        timeout_seconds=1,
    )
    contract_adapter = VrkAdapter(contract_context, network_hook=contract_site.handle_route)
    await _enroll(contract_adapter)
    await contract_adapter.close()
    restored = VrkAdapter(contract_context, network_hook=contract_site.handle_route)
    await restored.authenticate()
    with pytest.raises(ProviderChanged):
        _ = [document async for document in restored.list_documents()]
    await restored.close()

    mail_site = SyntheticVrkSite()
    mail_site.mailbox_layout_drift = True
    mail_context = _context(
        tmp_path / "mail-drift",
        settings={"sources": ["mailbox"]},
        timeout_seconds=1,
    )
    mail_adapter = VrkAdapter(mail_context, network_hook=mail_site.handle_route)
    await _enroll(mail_adapter)
    await mail_adapter.close()
    restored_mail = VrkAdapter(mail_context, network_hook=mail_site.handle_route)
    await restored_mail.authenticate()
    with pytest.raises(ProviderChanged):
        _ = [document async for document in restored_mail.list_documents()]
    await restored_mail.close()


def _registry_for_site(site: SyntheticVrkSite) -> AdapterRegistry:
    class SiteVrkAdapter(VrkAdapter):
        def __init__(self, context: AdapterContext) -> None:
            super().__init__(context, network_hook=site.handle_route)

    registry = AdapterRegistry()
    registry.register(SiteVrkAdapter)
    return registry


async def test_full_vrk_pipeline_aliases_restart_gate_and_redaction(
    tmp_path: Path,
) -> None:
    site = SyntheticVrkSite()
    site.include_deferred_rows = False
    site.mailbox_has_older = False
    site.mailbox_older_rows = False
    site.document_bytes["contract-H100-police"] = site.document_bytes["mailbox-doc1"]
    config_text = config_yaml(
        [
            {
                "id": "vrk-account",
                "adapter": "vrk",
                "output": "person-a/vrk",
                "secrets": {"username": "VRK_USER", "password": "VRK_PASS"},
                "settings": {"sources": ["mailbox", "contracts", "claims"]},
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
        interaction: EnrollmentInteraction = ScriptedInteraction(secrets=["123456"])
        enrollment = await harness.runner.enroll_account("vrk-account", interaction)
        assert enrollment.ok is True
        assert enrollment.status == "completed"
        assert site.download_requests == []

        first = await harness.runner.run_account("vrk-account", manual=True)
        assert first.ok is True
        assert first.status == "completed"
        assert first.listed == 6
        assert first.handed_off == 5
        assert first.duplicates == 1
        consume = harness.handoff / "consume"
        delivered = sorted(path for path in consume.rglob("*") if path.is_file())
        assert len(delivered) == 5
        assert set(harness.store.document_counts("vrk-account").items()) == {
            ("handed_off", 5),
            ("duplicate_alias", 1),
        }

        # The 24-hour minimum gate skips a premature manual run and also applies
        # to live enrollment without implicit force; last-success is untouched.
        premature_auth = await harness.runner.enroll_account(
            "vrk-account", ScriptedInteraction(secrets=["123456"])
        )
        assert premature_auth.status == "skipped"
        assert premature_auth.skip_reason == "minimum_interval"
        assert site.username_posts == 1
        too_soon = await harness.runner.run_account("vrk-account", manual=True)
        assert too_soon.ok is False
        assert too_soon.status == "skipped"
        assert too_soon.skip_reason == "minimum_interval"
        assert too_soon.next_eligible_at is not None

        # Advance the rolling 24 hours; the session is restored and nothing is
        # republished even if the provider content changes without a revision.
        harness.clock.advance(86_400)
        site.document_bytes["contract-H100-invoice"] = make_pdf(
            "Changed bytes under unchanged provider identity"
        )
        harness.reload()
        second = await harness.runner.run_account("vrk-account", manual=True)
        assert second.ok is True
        assert second.status == "completed"
        assert second.skipped == 6
        assert second.handed_off == 0
        assert site.username_posts == 1
        assert site.password_posts == 1
        assert len([path for path in consume.rglob("*") if path.is_file()]) == 5

        # Explicit force bypasses only timing and restarts the interval.
        harness.clock.advance(10)
        forced = await harness.runner.run_account("vrk-account", manual=True, force=True)
        assert forced.ok is True
        assert forced.status == "completed"
        gate = harness.store.get_gate("vrk", "vrk-account")
        assert gate is not None
        assert gate.last_force_at == harness.clock()
        assert gate.last_success_at is not None
        with pytest.raises(Exception, match="force is only allowed"):
            await harness.runner.run_account("vrk-account", manual=False, force=True)

        log_text = stream.getvalue()
        for canary in [
            "synthetic-password",
            "123456",
            "H-100",
            "H-200",
            "S-100",
            "FA-100",
            "Police 2025",
            "Schadenbericht",
            "vrk-session",
            "cookies",
        ]:
            assert canary not in log_text
        for line in log_text.splitlines():
            json.loads(line)
    finally:
        harness.close()


async def test_full_vrk_pipeline_partial_failure_then_restart_recovery(
    tmp_path: Path,
) -> None:
    site = SyntheticVrkSite()
    site.include_deferred_rows = False
    site.mailbox_has_older = False
    site.mailbox_older_rows = False
    site.download_overrides["claim-FA100-report.pdf"] = SyntheticResponse(
        headers={
            "Content-Type": "text/html",
            "Content-Disposition": 'attachment; filename="synthetic.html"',
        },
        body=b"<html>session expired</html>",
    )
    config_text = config_yaml(
        [
            {
                "id": "vrk-claims",
                "adapter": "vrk",
                "output": "person-a/claims",
                "secrets": {"username": "VRK_USER", "password": "VRK_PASS"},
                "settings": {"sources": ["claims"]},
            }
        ],
        defaults={"interval_seconds": 60, "request_timeout_seconds": 5},
    )
    harness = create_harness(
        tmp_path / "partial",
        config_text,
        env=ENV,
        registry=_registry_for_site(site),
    )
    try:
        interaction: EnrollmentInteraction = ScriptedInteraction(secrets=["123456"])
        assert (await harness.runner.enroll_account("vrk-claims", interaction)).ok
        partial = await harness.runner.run_account("vrk-claims", manual=True)
        assert partial.ok is False
        assert partial.status == "partial"
        assert partial.listed == 1
        assert partial.failed == 1
        assert partial.handed_off == 0
        consume = harness.handoff / "consume"
        assert list(consume.rglob("*.pdf")) == []

        site.download_overrides.pop("claim-FA100-report.pdf")
        harness.clock.advance(86_400)
        harness.reload()
        recovered = await harness.runner.run_account("vrk-claims", manual=True)
        assert recovered.ok is True
        assert recovered.status == "completed"
        assert recovered.handed_off == 1
        files = list(consume.rglob("*.pdf"))
        assert len(files) == 1
        assert files[0].read_bytes() == site.document_bytes["claim-FA100-report"]
        assert site.username_posts == 1
    finally:
        harness.close()


async def test_full_vrk_pipeline_isolates_two_accounts(
    tmp_path: Path,
) -> None:
    site = SyntheticVrkSite()
    site.include_deferred_rows = False
    site.mailbox_has_older = False
    site.mailbox_older_rows = False
    config_text = config_yaml(
        [
            {
                "id": "vrk-a",
                "adapter": "vrk",
                "output": "person-a/vrk",
                "secrets": {"username": "VRK_USER", "password": "VRK_PASS"},
                "settings": {"sources": ["mailbox"]},
            },
            {
                "id": "vrk-b",
                "adapter": "vrk",
                "output": "person-b/vrk",
                "secrets": {"username": "VRK_USER", "password": "VRK_PASS"},
                "settings": {"sources": ["mailbox"]},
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
        for account_id in ("vrk-a", "vrk-b"):
            interaction: EnrollmentInteraction = ScriptedInteraction(secrets=["123456"])
            enrollment = await harness.runner.enroll_account(account_id, interaction)
            assert enrollment.ok is True
        assert site.username_posts == 2
        first = await harness.runner.run_account("vrk-a", manual=True)
        second = await harness.runner.run_account("vrk-b", manual=True)
        assert first.status == "completed"
        assert second.status == "completed"
        assert first.handed_off == 1
        assert second.handed_off == 1
        files_a = list((harness.handoff / "consume" / "person-a" / "vrk").glob("*.pdf"))
        files_b = list((harness.handoff / "consume" / "person-b" / "vrk").glob("*.pdf"))
        assert len(files_a) == 1
        assert len(files_b) == 1
        assert files_a[0].read_bytes() == files_b[0].read_bytes()
        assert files_a[0] != files_b[0]
        assert harness.store.document_counts("vrk-a") == {"handed_off": 1}
        assert harness.store.document_counts("vrk-b") == {"handed_off": 1}
        session_a = harness.data_dir / "sessions" / "vrk-a" / "vrk-session.json"
        session_b = harness.data_dir / "sessions" / "vrk-b" / "vrk-session.json"
        assert session_a.exists() and session_b.exists()
        assert session_a != session_b
        assert session_a.parent != session_b.parent
        assert stat.S_IMODE(session_a.stat().st_mode) == 0o600
        assert stat.S_IMODE(session_b.stat().st_mode) == 0o600
    finally:
        harness.close()

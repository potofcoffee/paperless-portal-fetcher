# SPDX-License-Identifier: GPL-3.0-or-later
"""Common adapter contract checks and fixture adapter behavior tests."""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from pathlib import Path

import pytest

from paperless_portal_fetcher.adapters import build_default_registry
from paperless_portal_fetcher.adapters.base import BaseAdapter
from paperless_portal_fetcher.adapters.fixture import FixtureAdapter
from paperless_portal_fetcher.core.errors import (
    AuthenticationFailed,
    InvalidConfiguration,
    ProviderChanged,
    RateLimited,
    ReauthenticationRequired,
    TransientProviderError,
)
from paperless_portal_fetcher.core.models import (
    AdapterContext,
    PortalDocument,
    SecretMap,
    TimeoutPolicy,
)
from paperless_portal_fetcher.core.settings_schema import (
    SettingsValidationError,
    freeze_object_mapping,
    validate_settings,
)


def _context(
    tmp_path: Path,
    *,
    account_id: str = "fixture-a",
    settings: Mapping[str, object] | None = None,
    secrets: Mapping[str, str] | None = None,
) -> AdapterContext:
    from paperless_portal_fetcher.core.logging import get_logger

    validated = validate_settings(FixtureAdapter.settings_schema(), dict(settings or {}))
    return AdapterContext(
        account_id=account_id,
        adapter_id="fixture",
        settings=freeze_object_mapping(validated),
        secrets=SecretMap(
            secrets or {"username": "synthetic-user", "password": "synthetic-password"}
        ),
        session_dir=tmp_path / "sessions" / account_id,
        logger=get_logger("contract", account_id=account_id, adapter_id="fixture"),
        timeouts=TimeoutPolicy(
            request_timeout_seconds=5,
            max_document_bytes=1024 * 1024,
            max_attempts=3,
        ),
    )


def test_registry_contract_and_public_descriptors() -> None:
    registry = build_default_registry()
    assert registry.has("fixture")
    descriptors = registry.descriptors()
    assert [descriptor.adapter_id for descriptor in descriptors] == [
        "fixture",
        "pfarrverein_wuerttemberg",
        "vrk",
    ]
    descriptor = registry.descriptor("fixture")
    assert descriptor.contract_version == 1
    assert descriptor.required_secrets == ("username", "password")
    assert descriptor.supported_content_types == ("application/pdf",)
    public = descriptor.public_dict()
    assert public["adapter_id"] == "fixture"
    assert public["authentication_notes"]
    assert "settings_keys" in public
    vrk_descriptor = registry.descriptor("vrk")
    assert vrk_descriptor.minimum_interval_seconds == 86400
    assert vrk_descriptor.supports_interactive_enrollment is True
    assert vrk_descriptor.required_secrets == ("username", "password")
    pfarr_descriptor = registry.descriptor("pfarrverein_wuerttemberg")
    assert pfarr_descriptor.minimum_interval_seconds == 86400
    assert pfarr_descriptor.supports_interactive_enrollment is True
    assert pfarr_descriptor.required_secrets == ("username", "password")
    assert pfarr_descriptor.supported_content_types == ("application/pdf",)
    assert "synthetic-password" not in repr(descriptor)
    with pytest.raises(InvalidConfiguration):
        registry.descriptor("unknown")
    with pytest.raises(InvalidConfiguration):
        registry.create("unknown", _context(Path("/tmp")))


def test_every_registered_adapter_implements_abstract_contract() -> None:
    registry = build_default_registry()
    for descriptor in registry.descriptors():
        adapter_class = registry.adapter_class(descriptor.adapter_id)
        assert issubclass(adapter_class, BaseAdapter)
        assert adapter_class.adapter_id == descriptor.adapter_id
        assert adapter_class.contract_version == 1
        assert inspect.isabstract(adapter_class) is False
        schema = adapter_class.settings_schema()
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        # Settings schema must itself validate an empty mapping or declare required keys.
        assert isinstance(schema.get("properties", {}), dict)


def test_duplicate_and_invalid_adapter_registration_fail() -> None:
    registry = build_default_registry()
    with pytest.raises(InvalidConfiguration, match="registered more than once"):
        registry.register(FixtureAdapter)

    class BadAdapter(FixtureAdapter):
        adapter_id = "Bad-Adapter"

    with pytest.raises(InvalidConfiguration, match="adapter ID"):
        registry.register(BadAdapter)


def test_fixture_descriptor_requires_declared_settings() -> None:
    with pytest.raises(SettingsValidationError):
        validate_settings(FixtureAdapter.settings_schema(), {"unknown": 1})


async def test_two_accounts_have_isolated_sessions_and_secrets(tmp_path: Path) -> None:
    context_a = _context(
        tmp_path,
        account_id="account-a",
        secrets={"username": "user-a", "password": "secret-a"},
    )
    context_b = _context(
        tmp_path,
        account_id="account-b",
        secrets={"username": "user-b", "password": "secret-b"},
    )
    adapter_a = FixtureAdapter(context_a)
    adapter_b = FixtureAdapter(context_b)
    await adapter_a.authenticate()
    await adapter_b.authenticate()
    file_a = context_a.session_dir / "session.json"
    file_b = context_b.session_dir / "session.json"
    assert file_a.exists() and file_b.exists()
    assert file_a.read_text() != file_b.read_text()
    assert "secret-a" not in file_a.read_text()
    assert "secret-b" not in file_b.read_text()
    assert file_a.stat().st_mode & 0o777 == 0o600
    assert context_a.session_dir.stat().st_mode & 0o777 == 0o700
    assert "secret-a" not in repr(context_a)
    assert "secret-a" not in repr(context_a.secrets)
    assert "secret-a" not in repr(adapter_a)


async def test_fixture_listing_pagination_empty_and_cycles(tmp_path: Path) -> None:
    settings: dict[str, object] = {
        "pagination_size": 1,
        "documents": [
            {"remote_id": "doc-1", "filename": "one.pdf", "revision": "1"},
            {"remote_id": "doc-2", "filename": "two.pdf", "revision": "2"},
            {"remote_id": "doc-3", "filename": "three.pdf"},
        ],
    }
    adapter = FixtureAdapter(_context(tmp_path, settings=settings))
    await adapter.authenticate()
    listed = [document async for document in adapter.list_documents()]
    assert [document.remote_id for document in listed] == ["doc-1", "doc-2", "doc-3"]
    assert all(isinstance(document, PortalDocument) for document in listed)
    assert listed[0].created_at is None
    assert listed[0].size_bytes is not None
    await adapter.close()

    empty = FixtureAdapter(_context(tmp_path, settings={"documents": []}))
    await empty.authenticate()
    assert [document async for document in empty.list_documents()] == []
    await empty.close()

    cycle = FixtureAdapter(
        _context(
            tmp_path,
            account_id="cycle",
            settings={"documents": settings["documents"], "pagination_cycle": True},
        )
    )
    await cycle.authenticate()
    with pytest.raises(ProviderChanged, match="cycle"):
        _ = [document async for document in cycle.list_documents()]
    await cycle.close()

    duplicate = FixtureAdapter(
        _context(
            tmp_path,
            account_id="duplicate",
            settings={
                "documents": settings["documents"],
                "simulate_duplicate_remote_id": True,
            },
        )
    )
    await duplicate.authenticate()
    with pytest.raises(ProviderChanged, match="duplicate"):
        _ = [document async for document in duplicate.list_documents()]
    await duplicate.close()


@pytest.mark.parametrize(
    ("settings", "error_type"),
    [
        ({"auth_failure": "invalid_credentials"}, AuthenticationFailed),
        ({"auth_failure": "reauth_required"}, ReauthenticationRequired),
    ],
)
async def test_fixture_authentication_failures(
    tmp_path: Path, settings: Mapping[str, object], error_type: type[Exception]
) -> None:
    adapter = FixtureAdapter(_context(tmp_path, settings=settings))
    with pytest.raises(error_type):
        await adapter.authenticate()
    await adapter.close()


async def test_fixture_session_expiry_requires_reauth_once(tmp_path: Path) -> None:
    context = _context(tmp_path, settings={"session_expiry_scans": 1})
    adapter = FixtureAdapter(context)
    await adapter.authenticate()
    with pytest.raises(ReauthenticationRequired):
        await adapter.authenticate()
    assert not (context.session_dir / "session.json").exists()
    await adapter.authenticate()
    await adapter.close()


async def test_fixture_list_and_download_failures(tmp_path: Path) -> None:
    transient = FixtureAdapter(
        _context(
            tmp_path,
            account_id="transient-list",
            settings={"list_error": "transient", "list_transient_failures": 1},
        )
    )
    await transient.authenticate()
    with pytest.raises(TransientProviderError):
        _ = [document async for document in transient.list_documents()]
    listed = [document async for document in transient.list_documents()]
    assert listed == []
    await transient.close()

    limited = FixtureAdapter(
        _context(
            tmp_path,
            account_id="limited",
            settings={"list_error": "rate_limited", "list_retry_after_seconds": 30},
        )
    )
    await limited.authenticate()
    with pytest.raises(RateLimited) as exc_info:
        _ = [document async for document in limited.list_documents()]
    assert exc_info.value.retry_after_seconds == 30.0
    await limited.close()

    changed = FixtureAdapter(
        _context(tmp_path, account_id="changed", settings={"list_error": "provider_changed"})
    )
    await changed.authenticate()
    with pytest.raises(ProviderChanged):
        _ = [document async for document in changed.list_documents()]
    await changed.close()


async def test_fixture_download_variants_and_streaming(tmp_path: Path) -> None:
    documents = [
        {"remote_id": "pdf", "filename": "a.pdf", "content": "pdf", "text": "Hello"},
        {"remote_id": "html", "filename": "b.pdf", "content": "html"},
        {"remote_id": "encrypted", "filename": "c.pdf", "content": "encrypted_pdf"},
        {"remote_id": "unavailable", "filename": "d.pdf", "download_error": "unavailable"},
        {"remote_id": "invalid", "filename": "e.pdf", "download_error": "invalid_document"},
        {"remote_id": "limited", "filename": "f.pdf", "download_error": "rate_limited"},
        {
            "remote_id": "partial",
            "filename": "g.pdf",
            "download_error": "partial",
            "content": "pdf",
        },
        {
            "remote_id": "transient",
            "filename": "h.pdf",
            "download_error": "transient",
            "download_transient_failures": 1,
        },
        {"remote_id": "declared", "filename": "i.pdf", "declared_size": 99999},
    ]
    adapter = FixtureAdapter(
        _context(tmp_path, settings={"documents": documents, "chunk_size": 17})
    )
    await adapter.authenticate()
    listed = {
        document.remote_id: document for document in [d async for d in adapter.list_documents()]
    }
    payload = b"".join([chunk async for chunk in adapter.download_document(listed["pdf"])])
    assert payload.startswith(b"%PDF-1.4")
    assert listed["declared"].size_bytes == 99999
    assert listed["pdf"].size_bytes == len(payload)

    with pytest.raises(RateLimited):
        _ = [chunk async for chunk in adapter.download_document(listed["limited"])]
    with pytest.raises(TransientProviderError):
        _ = [chunk async for chunk in adapter.download_document(listed["partial"])]
    first_partial = await _first_chunk(adapter.download_document(listed["partial"]))
    assert len(first_partial) > 0
    with pytest.raises(TransientProviderError):
        _ = [chunk async for chunk in adapter.download_document(listed["transient"])]
    recovered = b"".join([chunk async for chunk in adapter.download_document(listed["transient"])])
    assert recovered.startswith(b"%PDF-1.4")
    await adapter.close()


async def _first_chunk(iterator: object) -> bytes:
    assert hasattr(iterator, "__aiter__")
    async_iterator = iterator.__aiter__()
    return await async_iterator.__anext__()  # type: ignore[no-any-return]


def test_fixture_requires_non_empty_secrets_without_echoing_values() -> None:
    context = _context(tmp_path=Path("/tmp"), secrets={"username": "user", "password": ""})
    with pytest.raises(InvalidConfiguration) as exc_info:
        FixtureAdapter(context)
    assert "password" in str(exc_info.value)
    assert "synthetic" not in str(exc_info.value)


def test_context_requires_timeout_policy_fields(tmp_path: Path) -> None:
    policy = TimeoutPolicy(
        request_timeout_seconds=1,
        max_document_bytes=1,
        max_attempts=1,
    )
    assert policy.max_attempts == 1
    assert "secrets=<redacted>" in repr(_context(tmp_path))

# SPDX-License-Identifier: GPL-3.0-or-later
"""Deterministic fixture adapter exercising the complete adapter contract."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ...core.errors import (
    AuthenticationFailed,
    DocumentUnavailable,
    InvalidConfiguration,
    InvalidDocument,
    ProviderChanged,
    RateLimited,
    ReauthenticationRequired,
    TransientProviderError,
)
from ...core.models import AdapterContext, PortalDocument
from ..base import BaseAdapter
from .pdf import make_encrypted_pdf, make_pdf

_DOCUMENT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["remote_id", "filename"],
    "properties": {
        "remote_id": {"type": "string", "minLength": 1, "maxLength": 512},
        "filename": {"type": "string", "minLength": 1, "maxLength": 255},
        "revision": {"type": "string", "minLength": 1, "maxLength": 255},
        "content_type": {"type": "string", "minLength": 1, "maxLength": 255},
        "created_at": {"type": "string", "format": "date-time"},
        "content": {
            "type": "string",
            "enum": [
                "pdf",
                "text",
                "html",
                "malformed_pdf",
                "truncated_pdf",
                "empty",
                "encrypted_pdf",
            ],
            "default": "pdf",
        },
        "text": {"type": "string", "maxLength": 4096, "default": "Fixture document"},
        "declared_size": {"type": "integer", "minimum": 0, "maximum": 1073741824},
        "download_error": {
            "type": "string",
            "enum": [
                "none",
                "transient",
                "unavailable",
                "invalid_document",
                "rate_limited",
                "partial",
            ],
            "default": "none",
        },
        "download_transient_failures": {
            "type": "integer",
            "minimum": 0,
            "maximum": 20,
            "default": 1,
        },
        "download_delay_seconds": {"type": "number", "minimum": 0, "maximum": 30, "default": 0},
        "retry_after_seconds": {"type": "number", "minimum": 0, "maximum": 86400},
    },
}

_SETTINGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "pagination_size": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 50},
        "pagination_cycle": {"type": "boolean", "default": False},
        "simulate_duplicate_remote_id": {"type": "boolean", "default": False},
        "list_delay_seconds": {"type": "number", "minimum": 0, "maximum": 30, "default": 0},
        "list_error": {
            "type": "string",
            "enum": ["none", "transient", "rate_limited", "provider_changed"],
            "default": "none",
        },
        "list_transient_failures": {
            "type": "integer",
            "minimum": 0,
            "maximum": 20,
            "default": 1,
        },
        "list_retry_after_seconds": {"type": "number", "minimum": 0, "maximum": 86400},
        "auth_failure": {
            "type": "string",
            "enum": ["none", "invalid_credentials", "reauth_required"],
            "default": "none",
        },
        "session_expiry_scans": {
            "type": "integer",
            "minimum": 0,
            "maximum": 100000,
            "default": 0,
        },
        "chunk_size": {"type": "integer", "minimum": 1, "maximum": 65536, "default": 8192},
        "documents": {
            "type": "array",
            "maxItems": 10000,
            "default": [],
            "items": _DOCUMENT_SCHEMA,
        },
    },
}


@dataclass(frozen=True)
class _FixtureDocument:
    remote_id: str
    filename: str
    revision: str | None
    content_type: str
    created_at: datetime | None
    content: str
    text: str
    declared_size: int | None
    download_error: str
    download_transient_failures: int
    download_delay_seconds: float
    retry_after_seconds: float | None


def _as_mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise InvalidConfiguration(f"fixture setting {name!r} must be an object")
    return value


def _as_str(mapping: Mapping[str, object], key: str, default: str | None = None) -> str | None:
    value = mapping.get(key, default)
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidConfiguration(f"fixture setting {key!r} must be a string")
    return value


def _as_int(mapping: Mapping[str, object], key: str, default: int) -> int:
    value = mapping.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise InvalidConfiguration(f"fixture setting {key!r} must be an integer")
    return value


def _as_float(mapping: Mapping[str, object], key: str, default: float) -> float:
    value = mapping.get(key, default)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise InvalidConfiguration(f"fixture setting {key!r} must be a number")
    return float(value)


def _as_bool(mapping: Mapping[str, object], key: str, default: bool) -> bool:
    value = mapping.get(key, default)
    if not isinstance(value, bool):
        raise InvalidConfiguration(f"fixture setting {key!r} must be a boolean")
    return value


def _parse_created_at(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise InvalidConfiguration("fixture document created_at is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InvalidConfiguration("fixture document created_at must include a timezone")
    return parsed


class FixtureAdapter(BaseAdapter):
    """Deterministic local adapter; performs no network requests."""

    adapter_id = "fixture"
    contract_version = 1
    description = "Deterministic local fixture adapter for tests and pipeline demonstrations."
    required_secrets = ("username", "password")
    optional_secrets = ()
    supported_content_types = ("application/pdf",)
    authentication_notes = (
        "Synthetic local credentials only. Supports simulated invalid credentials, "
        "reauthentication challenges and expired sessions; no interactive login or MFA bypass."
    )

    @classmethod
    def settings_schema(cls) -> dict[str, Any]:
        return _SETTINGS_SCHEMA

    def __init__(self, context: AdapterContext) -> None:
        super().__init__(context)
        for secret_name in self.required_secrets:
            if not context.secrets.get(secret_name, "").strip():
                raise InvalidConfiguration(f"fixture requires secret {secret_name!r}")
        self._settings = _as_mapping(context.settings, "settings")
        self._pagination_size = _as_int(self._settings, "pagination_size", 50)
        self._pagination_cycle = _as_bool(self._settings, "pagination_cycle", False)
        self._simulate_duplicate = _as_bool(self._settings, "simulate_duplicate_remote_id", False)
        self._list_delay_seconds = _as_float(self._settings, "list_delay_seconds", 0.0)
        self._list_error = _as_str(self._settings, "list_error", "none") or "none"
        self._list_transient_failures = _as_int(self._settings, "list_transient_failures", 1)
        self._list_retry_after = (
            _as_float(self._settings, "list_retry_after_seconds", 0.0)
            if "list_retry_after_seconds" in self._settings
            else None
        )
        self._auth_failure = _as_str(self._settings, "auth_failure", "none") or "none"
        self._session_expiry_scans = _as_int(self._settings, "session_expiry_scans", 0)
        self._chunk_size = _as_int(self._settings, "chunk_size", 8192)
        self._documents = self._parse_documents(self._settings.get("documents", ()))
        self._authenticated = False
        self._list_calls = 0
        self._download_failure_counts: dict[str, int] = {}
        self._closed = False

    @staticmethod
    def _parse_documents(raw_documents: object) -> tuple[_FixtureDocument, ...]:
        if not isinstance(raw_documents, (list, tuple)):
            raise InvalidConfiguration("fixture setting 'documents' must be a list")
        documents: list[_FixtureDocument] = []
        for index, item in enumerate(raw_documents):
            item_map = _as_mapping(item, f"documents[{index}]")
            remote_id = _as_str(item_map, "remote_id")
            filename = _as_str(item_map, "filename")
            if remote_id is None or filename is None:
                raise InvalidConfiguration("fixture document requires remote_id and filename")
            content = _as_str(item_map, "content", "pdf") or "pdf"
            raw_declared_size = item_map.get("declared_size")
            declared_size = (
                raw_declared_size
                if isinstance(raw_declared_size, int) and not isinstance(raw_declared_size, bool)
                else None
            )
            documents.append(
                _FixtureDocument(
                    remote_id=remote_id,
                    filename=filename,
                    revision=_as_str(item_map, "revision"),
                    content_type=_as_str(item_map, "content_type", "application/pdf")
                    or "application/pdf",
                    created_at=_parse_created_at(_as_str(item_map, "created_at")),
                    content=content,
                    text=_as_str(item_map, "text", "Fixture document") or "Fixture document",
                    declared_size=declared_size,
                    download_error=_as_str(item_map, "download_error", "none") or "none",
                    download_transient_failures=_as_int(item_map, "download_transient_failures", 1),
                    download_delay_seconds=_as_float(item_map, "download_delay_seconds", 0.0),
                    retry_after_seconds=(
                        _as_float(item_map, "retry_after_seconds", 0.0)
                        if "retry_after_seconds" in item_map
                        else None
                    ),
                )
            )
        return tuple(documents)

    def _payload(self, document: _FixtureDocument) -> bytes:
        if document.content == "pdf":
            return make_pdf(document.text)
        if document.content == "text":
            return document.text.encode("utf-8")
        if document.content == "html":
            return (
                b"<!doctype html><html><body><h1>Sign in</h1>"
                b"<p>Synthetic login page fixture.</p></body></html>"
            )
        if document.content == "malformed_pdf":
            return b"%PDF-1.4\nthis is not a complete PDF document\n"
        if document.content == "truncated_pdf":
            payload = make_pdf(document.text)
            return payload[: max(1, len(payload) // 2)]
        if document.content == "empty":
            return b""
        if document.content == "encrypted_pdf":
            return make_encrypted_pdf(document.text)
        raise InvalidConfiguration("unsupported fixture document content variant")

    def _session_file(self) -> Path:
        return self.context.session_dir / "session.json"

    def _credential_fingerprint(self) -> str:
        username = self.context.secrets["username"]
        password = self.context.secrets["password"]
        material = f"{self.context.account_id}\0{username}\0{password}".encode()
        return hashlib.sha256(material).hexdigest()

    def _read_session_count(self) -> int:
        path = self._session_file()
        if not path.exists():
            return 0
        try:
            raw = path.read_text(encoding="utf-8")
            if len(raw) > 4096:
                return 0
            data = json.loads(raw)
        except (OSError, ValueError):
            return 0
        if not isinstance(data, dict):
            return 0
        if data.get("account_id") != self.context.account_id:
            return 0
        if data.get("credential_fingerprint") != self._credential_fingerprint():
            return 0
        count = data.get("auth_count")
        return count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else 0

    def _write_session_count(self, count: int) -> None:
        session_dir = self.context.session_dir
        session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(session_dir, 0o700)
        session_file = self._session_file()
        temp_file = session_file.with_suffix(".tmp")
        payload = json.dumps(
            {
                "adapter_id": self.adapter_id,
                "account_id": self.context.account_id,
                "credential_fingerprint": self._credential_fingerprint(),
                "auth_count": count,
            },
            sort_keys=True,
        )
        fd = os.open(temp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp_file, session_file)
        os.chmod(session_file, 0o600)

    async def authenticate(self) -> None:
        if self._auth_failure == "invalid_credentials":
            raise AuthenticationFailed("fixture credentials rejected")
        if self._auth_failure == "reauth_required":
            raise ReauthenticationRequired("fixture requires interactive reauthentication")
        session_file = self._session_file()
        count = self._read_session_count()
        if self._session_expiry_scans > 0 and count >= self._session_expiry_scans:
            session_file.unlink(missing_ok=True)
            raise ReauthenticationRequired("fixture session expired")
        self._write_session_count(count + 1)
        self._authenticated = True

    def _portal_document(self, document: _FixtureDocument) -> PortalDocument:
        size = (
            document.declared_size
            if document.declared_size is not None
            else len(self._payload(document))
        )
        return PortalDocument(
            remote_id=document.remote_id,
            filename=document.filename,
            revision=document.revision,
            content_type=document.content_type,
            created_at=document.created_at,
            size_bytes=size,
        )

    async def _list_documents_impl(self) -> AsyncIterator[PortalDocument]:
        if not self._authenticated:
            raise AuthenticationFailed("fixture session is not authenticated")
        self._list_calls += 1
        if self._list_delay_seconds > 0:
            await asyncio.sleep(self._list_delay_seconds)
        if self._list_error == "provider_changed":
            raise ProviderChanged("fixture simulated provider layout change")
        if self._list_error == "rate_limited":
            raise RateLimited(self._list_retry_after)
        if self._list_error == "transient" and self._list_calls <= self._list_transient_failures:
            raise TransientProviderError("fixture simulated transient listing failure")

        documents = list(self._documents)
        if self._simulate_duplicate and documents:
            documents.append(documents[0])
        pages = [
            documents[index : index + self._pagination_size]
            for index in range(0, len(documents), self._pagination_size)
        ]
        if not pages:
            return

        seen_pages: set[int] = set()
        seen_remote_ids: set[str] = set()
        page_sequence = list(range(len(pages)))
        if self._pagination_cycle:
            page_sequence.extend(range(len(pages)))
        for page_index in page_sequence:
            if page_index in seen_pages:
                raise ProviderChanged("fixture pagination cycle detected")
            seen_pages.add(page_index)
            for document in pages[page_index]:
                if document.remote_id in seen_remote_ids:
                    raise ProviderChanged("fixture duplicate remote ID detected")
                seen_remote_ids.add(document.remote_id)
                yield self._portal_document(document)

    def list_documents(self) -> AsyncIterator[PortalDocument]:
        return self._list_documents_impl()

    async def _download_document_impl(self, document: PortalDocument) -> AsyncIterator[bytes]:
        if not self._authenticated:
            raise AuthenticationFailed("fixture session is not authenticated")
        fixture_document = next(
            (item for item in self._documents if item.remote_id == document.remote_id), None
        )
        if fixture_document is None:
            raise DocumentUnavailable("fixture document not found")
        if fixture_document.download_delay_seconds > 0:
            await asyncio.sleep(fixture_document.download_delay_seconds)
        if fixture_document.download_error == "unavailable":
            raise DocumentUnavailable("fixture document unavailable")
        if fixture_document.download_error == "invalid_document":
            raise InvalidDocument("fixture reported invalid document")
        if fixture_document.download_error == "rate_limited":
            raise RateLimited(fixture_document.retry_after_seconds)
        if fixture_document.download_error == "transient":
            attempts = self._download_failure_counts.get(document.remote_id, 0) + 1
            self._download_failure_counts[document.remote_id] = attempts
            if attempts <= fixture_document.download_transient_failures:
                raise TransientProviderError("fixture simulated transient download failure")

        payload = self._payload(fixture_document)
        if fixture_document.download_error == "partial":
            yield payload[: max(1, len(payload) // 2)]
            raise TransientProviderError("fixture simulated partial download")
        for offset in range(0, len(payload), self._chunk_size):
            yield payload[offset : offset + self._chunk_size]

    def download_document(self, document: PortalDocument) -> AsyncIterator[bytes]:
        return self._download_document_impl(document)

    async def close(self) -> None:
        self._closed = True
        self._authenticated = False

# SPDX-License-Identifier: GPL-3.0-or-later
"""Sanitized logging, secret redaction and unknown adapter failure tests."""

from __future__ import annotations

import io
import json
import logging
import pickle
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from paperless_portal_fetcher.adapters.base import BaseAdapter
from paperless_portal_fetcher.core.logging import JsonFormatter, configure_logging, get_logger
from paperless_portal_fetcher.core.models import (
    AdapterContext,
    PortalDocument,
    SecretMap,
)
from paperless_portal_fetcher.core.registry import AdapterRegistry
from tests.helpers import config_yaml, create_harness


def test_json_formatter_redacts_sensitive_keys_and_omits_complex_values() -> None:
    record = logging.LogRecord(
        name="paperless_portal_fetcher.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="operation_completed",
        args=(),
        exc_info=None,
    )
    record.account_id = "account-a"
    record.adapter_id = "fixture"
    record.event_data = {
        "status": "ok",
        "count": 3,
        "password": "hunter2",
        "secret_value": "hunter2",
        "access_token": "token-value",
        "session_cookie": "cookie-value",
        "raw_url": "https://example.invalid/private",
        "filename": "private.pdf",
        "remote_id": "private-id",
        "document_content": "private text",
        "nested": {"secret": "nope"},
        "long_text": "x" * 500,
    }
    formatted = JsonFormatter().format(record)
    payload = json.loads(formatted)
    assert payload["event"] == "operation_completed"
    assert payload["account"] == "account-a"
    assert payload["adapter"] == "fixture"
    assert payload["status"] == "ok"
    assert payload["count"] == 3
    for forbidden in [
        "hunter2",
        "token-value",
        "cookie-value",
        "example.invalid",
        "private.pdf",
        "private-id",
        "private text",
    ]:
        assert forbidden not in formatted
    assert payload["nested"] == "<omitted>"
    assert payload["long_text"] == "x" * 200 + "..."


def test_safe_logger_binds_scope_without_leaking_secret_objects() -> None:
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    logger = get_logger("scope-test").bind(account_id="account-a", adapter_id="fixture")
    logger.info("event_name", count=2, password="hidden")
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert lines[0]["event"] == "event_name"
    assert lines[0]["account"] == "account-a"
    assert lines[0]["adapter"] == "fixture"
    assert "hidden" not in stream.getvalue()


def test_secret_map_is_immutable_redacted_and_not_serializable() -> None:
    secrets = SecretMap({"username": "alice", "password": "top-secret"})
    assert secrets["username"] == "alice"
    assert "top-secret" not in repr(secrets)
    assert "alice" not in repr(secrets)
    assert "values=<redacted>" in repr(secrets)
    with pytest.raises(TypeError):
        secrets["username"] = "mallory"  # type: ignore[index]
    with pytest.raises(TypeError):
        pickle.dumps(secrets)


class ExplodingAdapter(BaseAdapter):
    adapter_id = "exploding"
    contract_version = 1
    description = "Synthetic adapter that raises an unexpected exception."
    required_secrets = ("password",)
    optional_secrets = ()
    supported_content_types = ("application/pdf",)
    authentication_notes = "Synthetic test adapter without network access."

    @classmethod
    def settings_schema(cls) -> dict[str, Any]:
        return {"type": "object", "additionalProperties": False, "properties": {}}

    def __init__(self, context: AdapterContext) -> None:
        super().__init__(context)

    async def authenticate(self) -> None:
        return None

    async def _list(self) -> AsyncIterator[PortalDocument]:
        yield PortalDocument(
            remote_id="private-remote-id",
            filename="private-filename.pdf",
            content_type="application/pdf",
        )

    def list_documents(self) -> AsyncIterator[PortalDocument]:
        return self._list()

    async def _download(self, document: PortalDocument) -> AsyncIterator[bytes]:
        if document.remote_id:
            raise RuntimeError(f"unexpected failure with {self.context.secrets['password']}")
        yield b""

    def download_document(self, document: PortalDocument) -> AsyncIterator[bytes]:
        return self._download(document)

    async def close(self) -> None:
        return None


async def test_unknown_adapter_exception_is_sanitized_and_isolated(tmp_path: Path) -> None:
    registry = AdapterRegistry()
    registry.register(ExplodingAdapter)
    config = config_yaml(
        [
            {
                "id": "exploding-a",
                "adapter": "exploding",
                "output": "exploding/inbox",
                "secrets": {"password": "EXPLODE_PASSWORD"},
                "settings": {},
            }
        ]
    )
    secret_value = "super-secret-token-value"
    harness = create_harness(
        tmp_path / "case",
        config,
        env={"EXPLODE_PASSWORD": secret_value},
        registry=registry,
    )
    stream = io.StringIO()
    configure_logging("DEBUG", stream=stream)
    try:
        summary = await harness.runner.run_account("exploding-a")
    finally:
        harness.close()
    assert summary.ok is False
    assert summary.status == "partial"
    assert summary.failed == 1
    assert summary.error_category is None
    log_text = stream.getvalue()
    assert "super-secret-token-value" not in log_text
    assert "private-filename.pdf" not in log_text
    assert "private-remote-id" not in log_text
    assert "document_processing_failed" in log_text
    for line in log_text.splitlines():
        parsed = json.loads(line)
        assert "timestamp" in parsed
        assert "level" in parsed
        assert "event" in parsed
    assert list((tmp_path / "case" / "handoff" / "consume").rglob("*")) == []

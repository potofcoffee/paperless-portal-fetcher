# SPDX-License-Identifier: GPL-3.0-or-later
"""Sanitized structured logging.

Log records contain a timestamp, level, event name and an allow-listed set of
primitive operational fields. Keys that could carry secrets are redacted by
defense in depth, and exceptions are never formatted with their message bodies.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import TextIO

_SENSITIVE_KEY_PARTS = (
    "secret",
    "password",
    "passwd",
    "token",
    "cookie",
    "credential",
    "authorization",
    "session",
    "url",
    "filename",
    "remote_id",
    "content",
)


def _redact_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def _sanitize_value(value: object) -> object:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if len(value) > 200:
            return value[:200] + "..."
        return value
    return "<omitted>"


class JsonFormatter(logging.Formatter):
    """Format records as single-line JSON without free-form sensitive payloads."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
            "level": record.levelname,
            "event": record.getMessage(),
        }
        account_id = getattr(record, "account_id", None)
        if isinstance(account_id, str):
            payload["account"] = account_id
        adapter_id = getattr(record, "adapter_id", None)
        if isinstance(adapter_id, str):
            payload["adapter"] = adapter_id
        data = getattr(record, "event_data", None)
        if isinstance(data, dict):
            for key, value in data.items():
                if not isinstance(key, str) or _redact_key(key):
                    continue
                payload[key] = _sanitize_value(value)
        return json.dumps(payload, separators=(",", ":"), sort_keys=True)


class SafeLogger:
    """Scoped logger exposed to adapters and core services."""

    def __init__(
        self,
        logger: logging.Logger,
        *,
        account_id: str | None = None,
        adapter_id: str | None = None,
    ) -> None:
        self._logger = logger
        self._account_id = account_id
        self._adapter_id = adapter_id

    def _emit(self, level: int, event: str, fields: dict[str, object]) -> None:
        if not self._logger.isEnabledFor(level):
            return
        extra: dict[str, object] = {"event_data": fields}
        if self._account_id is not None:
            extra["account_id"] = self._account_id
        if self._adapter_id is not None:
            extra["adapter_id"] = self._adapter_id
        self._logger.log(level, event, extra=extra)

    def debug(self, event: str, **fields: object) -> None:
        self._emit(logging.DEBUG, event, fields)

    def info(self, event: str, **fields: object) -> None:
        self._emit(logging.INFO, event, fields)

    def warning(self, event: str, **fields: object) -> None:
        self._emit(logging.WARNING, event, fields)

    def error(self, event: str, **fields: object) -> None:
        self._emit(logging.ERROR, event, fields)

    def bind(self, *, account_id: str | None = None, adapter_id: str | None = None) -> SafeLogger:
        return SafeLogger(
            self._logger,
            account_id=account_id if account_id is not None else self._account_id,
            adapter_id=adapter_id if adapter_id is not None else self._adapter_id,
        )

    def __repr__(self) -> str:
        return f"SafeLogger(account_id={self._account_id!r}, adapter_id={self._adapter_id!r})"


def configure_logging(level: str = "INFO", stream: TextIO | None = None) -> None:
    """Configure sanitized JSON logging for the CLI process."""

    numeric = getattr(logging, level.upper(), logging.INFO)
    if not isinstance(numeric, int):
        numeric = logging.INFO
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger("paperless_portal_fetcher")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(numeric)
    root.propagate = False


def get_logger(
    name: str,
    *,
    account_id: str | None = None,
    adapter_id: str | None = None,
) -> SafeLogger:
    """Return a scoped safe logger. The root application logger is configured by the CLI."""

    return SafeLogger(
        logging.getLogger(f"paperless_portal_fetcher.{name}"),
        account_id=account_id,
        adapter_id=adapter_id,
    )

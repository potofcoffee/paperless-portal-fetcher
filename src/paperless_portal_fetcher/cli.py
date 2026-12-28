# SPDX-License-Identifier: GPL-3.0-or-later
"""Command-line interface shared by the scheduler and one-shot operations."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import json
import os
import signal
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .adapters import build_default_registry
from .core.config import AppConfig, parse_config
from .core.delivery import DeliveryManager
from .core.errors import FetcherError, InvalidConfiguration
from .core.locking import is_lock_held
from .core.logging import configure_logging, get_logger
from .core.registry import AdapterRegistry
from .core.runner import AccountRunSummary, AuthEnrollmentSummary, Runner
from .core.scheduler import Scheduler
from .core.state import AccountRecord, StateStore


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="paperless-portal-fetcher",
        description="Fetch provider documents into a Paperless handoff directory.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("/app/config.yaml"),
        help="Path to configuration YAML (default: /app/config.yaml).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=Path("/data"),
        help="Private persistent state directory (default: /data).",
    )
    parser.add_argument(
        "--handoff",
        type=Path,
        default=Path("/handoff"),
        help="Handoff mount root containing staging/ and consume/ (default: /handoff).",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        help="Sanitized JSON log level (default: INFO).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("validate", help="Validate configuration and local prerequisites.")
    sub.add_parser("serve", help="Run the scheduled polling service.")
    sub.add_parser("status", help="Show service and per-account sanitized status.")
    sub.add_parser("healthcheck", help="Check whether the scheduler lock is held.")

    fetch = sub.add_parser("fetch", help="Run a one-shot scan.")
    fetch_group = fetch.add_mutually_exclusive_group(required=True)
    fetch_group.add_argument("--all", action="store_true", help="Fetch all enabled accounts.")
    fetch_group.add_argument("--account", help="Fetch one account ID.")
    fetch.add_argument(
        "--force",
        action="store_true",
        help="Bypass only the configured timing gate for one explicit --account run.",
    )

    auth = sub.add_parser(
        "auth",
        help="Perform explicit operator-controlled authentication enrollment.",
    )
    auth.add_argument("--account", required=True, help="Account ID to enroll.")

    test_account = sub.add_parser(
        "test-account", help="Authenticate and list documents without downloading."
    )
    test_account.add_argument("--account", required=True, help="Account ID to test.")

    adapters = sub.add_parser("adapters", help="Inspect registered adapters.")
    adapters_sub = adapters.add_subparsers(dest="adapters_command", required=True)
    adapters_sub.add_parser("list", help="List registered adapters without credentials.")

    retry = sub.add_parser("retry", help="Retry an uncertain delivery record.")
    retry.add_argument("--account", required=True, help="Account ID.")
    retry.add_argument("--document", required=True, help="Opaque local ledger document ID.")
    retry.add_argument(
        "--confirm-uncertain",
        action="store_true",
        help="Confirm that possible duplicate Paperless consumption is understood.",
    )

    backup = sub.add_parser("backup", help="Write a consistent SQLite ledger backup.")
    backup.add_argument("destination", type=Path, help="Destination backup file path.")

    return parser


class TerminalEnrollmentInteraction:
    """Interactive terminal enrollment input; secrets are never echoed or stored."""

    async def request_secret(self, label: str) -> str:
        return await asyncio.to_thread(getpass.getpass, f"{label} ")

    async def confirm(self, label: str) -> bool:
        answer = await asyncio.to_thread(input, f"{label} [y/N]: ")
        return answer.strip().casefold() in {"y", "yes", "ja"}


def _load_config(args: argparse.Namespace, registry: AdapterRegistry) -> AppConfig:
    config_path = args.config if isinstance(args.config, Path) else Path(str(args.config))
    return parse_config(config_path, environ=os.environ, registry=registry)


def _print_json(payload: object) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _status_payload(
    config: AppConfig,
    store: StateStore,
    *,
    scheduler_running: bool,
) -> dict[str, object]:
    accounts_payload: list[dict[str, object]] = []
    for account in config.accounts:
        record = store.get_account(account.id)
        base: dict[str, object] = {
            "id": account.id,
            "adapter": account.adapter,
            "enabled": account.enabled,
            "output": account.output,
        }
        minimum = account.adapter_minimum_interval_seconds
        gate = store.get_gate(account.adapter, account.id)
        if record is None:
            base.update(
                {
                    "health": "unknown",
                    "paused_reason": None,
                    "last_outcome": None,
                    "last_skip_reason": None,
                    "last_attempt_at": None,
                    "last_scan_at": None,
                    "next_due_at": None,
                    "cooldown_until": None,
                    "last_error_category": None,
                    "consecutive_failures": 0,
                    "documents": {},
                    "failure_categories": [],
                    "incomplete_sources": [],
                }
            )
        else:
            base.update(_record_status(record))
            base["documents"] = store.document_counts(account.id)
            base["failure_categories"] = store.recent_failure_categories(account.id)
        next_eligible: datetime | None = None
        if gate is not None and gate.last_attempt_at is not None and minimum is not None:
            next_eligible = gate.last_attempt_at + timedelta(seconds=minimum)
        if (
            gate is not None
            and gate.provider_cooldown_until is not None
            and (next_eligible is None or gate.provider_cooldown_until > next_eligible)
        ):
            next_eligible = gate.provider_cooldown_until
        base.update(
            {
                "minimum_interval_seconds": minimum,
                "scheduled_interval_seconds": account.scheduled_interval_seconds,
                "next_eligible_at": _iso(next_eligible),
                "last_success_at": _iso(gate.last_success_at) if gate else None,
                "last_force_at": _iso(gate.last_force_at) if gate else None,
                "provider_cooldown_until": _iso(gate.provider_cooldown_until) if gate else None,
            }
        )
        accounts_payload.append(base)
    return {
        "service": {"scheduler": "running" if scheduler_running else "stopped"},
        "accounts": accounts_payload,
    }


def _record_status(record: AccountRecord) -> dict[str, object]:
    return {
        "health": record.health,
        "paused_reason": record.paused_reason,
        "last_outcome": record.last_outcome,
        "last_skip_reason": record.last_skip_reason,
        "last_attempt_at": _iso(record.last_attempt_at),
        "last_scan_at": _iso(record.last_scan_at),
        "next_due_at": _iso(record.next_due_at),
        "cooldown_until": _iso(record.cooldown_until),
        "last_error_category": record.last_error_category,
        "consecutive_failures": record.consecutive_failures,
        "incomplete_sources": [dict(item) for item in record.last_incomplete_sources],
    }


async def _command_fetch(args: argparse.Namespace, config: AppConfig, store: StateStore) -> int:
    registry = build_default_registry()
    delivery = DeliveryManager(args.handoff)
    runner = Runner(
        config=config,
        registry=registry,
        store=store,
        delivery=delivery,
    )
    force = bool(getattr(args, "force", False))
    if getattr(args, "all", False):
        if force:
            raise InvalidConfiguration("--force is only supported with --account ID")
        account_ids = [account.id for account in config.enabled_accounts()]
    else:
        account_id = str(getattr(args, "account", ""))
        account = config.account(account_id)
        if account is None:
            raise InvalidConfiguration(f"unknown account {account_id!r}")
        if not account.enabled:
            raise InvalidConfiguration(f"account {account_id!r} is disabled")
        account_ids = [account.id]
    summaries: list[AccountRunSummary] = []
    for account_id in account_ids:
        summaries.append(await runner.run_account(account_id, manual=True, force=force))
    payload = {
        "accounts": [summary.public_dict() for summary in summaries],
        "ok": all(summary.ok for summary in summaries),
    }
    _print_json(payload)
    return 0 if payload["ok"] else 1


async def _command_test_account(
    args: argparse.Namespace, config: AppConfig, store: StateStore
) -> int:
    registry = build_default_registry()
    delivery = DeliveryManager(args.handoff)
    runner = Runner(
        config=config,
        registry=registry,
        store=store,
        delivery=delivery,
    )
    summary = await runner.test_account(str(getattr(args, "account", "")))
    _print_json(summary.public_dict())
    return 0 if summary.ok else 1


async def _command_auth(args: argparse.Namespace, config: AppConfig, store: StateStore) -> int:
    registry = build_default_registry()
    delivery = DeliveryManager(args.handoff)
    runner = Runner(
        config=config,
        registry=registry,
        store=store,
        delivery=delivery,
    )
    summary: AuthEnrollmentSummary = await runner.enroll_account(
        str(getattr(args, "account", "")), TerminalEnrollmentInteraction()
    )
    _print_json(summary.public_dict())
    return 0 if summary.ok else 1


async def _command_retry(args: argparse.Namespace, config: AppConfig, store: StateStore) -> int:
    registry = build_default_registry()
    delivery = DeliveryManager(args.handoff)
    runner = Runner(
        config=config,
        registry=registry,
        store=store,
        delivery=delivery,
    )
    summary = await runner.retry_document(
        str(getattr(args, "account", "")),
        str(getattr(args, "document", "")),
        confirm_uncertain=bool(getattr(args, "confirm_uncertain", False)),
    )
    _print_json(summary.public_dict())
    return 0 if summary.ok else 1


async def _dispatch(args: argparse.Namespace) -> int:
    command = str(args.command)
    if command == "adapters":
        if str(getattr(args, "adapters_command", "")) != "list":
            raise InvalidConfiguration("unknown adapters command")
        registry = build_default_registry()
        _print_json(
            {"adapters": [descriptor.public_dict() for descriptor in registry.descriptors()]}
        )
        return 0

    if command == "backup":
        destination = (
            args.destination if isinstance(args.destination, Path) else Path(str(args.destination))
        )
        store = StateStore(args.data_dir)
        try:
            store.backup(destination)
        finally:
            store.close()
        print(f"Backup created: {destination}")
        return 0

    if command == "healthcheck":
        held = is_lock_held(Path(args.data_dir) / "locks" / "scheduler.lock")
        return 0 if held else 1

    registry = build_default_registry()
    if command == "validate":
        config = _load_config(args, registry)
        delivery = DeliveryManager(args.handoff)
        delivery.validate_layout()
        store = StateStore(args.data_dir)
        try:
            for account in config.accounts:
                store.check_account_identity(account.id, account.adapter, account.output)
        finally:
            store.close()
        print(
            f"Configuration valid: {len(config.accounts)} account(s), "
            f"{len(config.enabled_accounts())} enabled"
        )
        return 0

    config = _load_config(args, registry)
    store = StateStore(args.data_dir)
    try:
        if command == "serve":
            delivery = DeliveryManager(args.handoff)
            delivery.validate_layout()
            runner = Runner(
                config=config,
                registry=registry,
                store=store,
                delivery=delivery,
            )
            scheduler = Scheduler(config=config, runner=runner, store=store)
            stop_event = asyncio.Event()
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                with contextlib.suppress(NotImplementedError):
                    loop.add_signal_handler(sig, stop_event.set)
            await scheduler.run(stop_event)
            return 0
        if command == "fetch":
            return await _command_fetch(args, config, store)
        if command == "status":
            scheduler_running = is_lock_held(store.locks_dir / "scheduler.lock")
            _print_json(_status_payload(config, store, scheduler_running=scheduler_running))
            return 0
        if command == "test-account":
            return await _command_test_account(args, config, store)
        if command == "auth":
            return await _command_auth(args, config, store)
        if command == "retry":
            return await _command_retry(args, config, store)
        raise InvalidConfiguration(f"unknown command {command!r}")
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    log_level = str(getattr(args, "log_level", "INFO"))
    configure_logging(log_level)
    logger = get_logger("cli")
    try:
        return asyncio.run(_dispatch(args))
    except FetcherError as exc:
        logger.error("command_failed", operation=str(args.command), error_category=exc.category)
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception:
        logger.error(
            "command_failed",
            operation=str(args.command),
            error_category="internal_error",
        )
        print("error: internal_error", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

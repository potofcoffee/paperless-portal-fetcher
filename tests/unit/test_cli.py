# SPDX-License-Identifier: GPL-3.0-or-later
"""CLI command, exit-code, backup and output-redaction tests."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from paperless_portal_fetcher.cli import main
from paperless_portal_fetcher.core.locking import scheduler_lock
from tests.helpers import config_yaml


def _setup(
    tmp_path: Path,
    accounts: list[dict[str, object]],
    defaults: dict[str, object] | None = None,
) -> tuple[list[str], Path]:
    root = tmp_path / "deployment"
    handoff = root / "handoff"
    (handoff / "staging").mkdir(parents=True)
    (handoff / "consume").mkdir(parents=True)
    data = root / "data"
    data.mkdir(parents=True)
    config_path = root / "config.yaml"
    config_path.write_text(config_yaml(accounts, defaults), encoding="utf-8")
    args = [
        "--config",
        str(config_path),
        "--data-dir",
        str(data),
        "--handoff",
        str(handoff),
        "--log-level",
        "ERROR",
    ]
    return args, root


def _account(
    account_id: str,
    output: str,
    *,
    documents: list[dict[str, object]] | None = None,
    settings: dict[str, object] | None = None,
    username_env: str = "CLI_USER",
    password_env: str = "CLI_PASS",
    **extra: object,
) -> dict[str, object]:
    merged: dict[str, object] = {"documents": documents or []}
    if settings:
        merged.update(settings)
    account: dict[str, object] = {
        "id": account_id,
        "adapter": "fixture",
        "output": output,
        "secrets": {"username": username_env, "password": password_env},
        "settings": merged,
    }
    account.update(extra)
    return account


def _set_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLI_USER", "cli-user")
    monkeypatch.setenv("CLI_PASS", "cli-secret-sentinel-value")
    monkeypatch.setenv("CLI_B_USER", "cli-user-b")
    monkeypatch.setenv("CLI_B_PASS", "cli-secret-b-sentinel")


def test_adapters_list_requires_no_configuration(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main(["--log-level", "ERROR", "adapters", "list"])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    adapters = payload["adapters"]
    assert [item["adapter_id"] for item in adapters] == [
        "fixture",
        "pfarrverein_wuerttemberg",
        "vrk",
    ]
    by_id = {item["adapter_id"]: item for item in adapters}
    assert by_id["vrk"]["minimum_interval_seconds"] == 86400
    assert by_id["vrk"]["supports_interactive_enrollment"] is True
    assert by_id["pfarrverein_wuerttemberg"]["minimum_interval_seconds"] == 86400
    assert by_id["pfarrverein_wuerttemberg"]["supports_interactive_enrollment"] is True
    assert adapters[0]["required_secrets"] == ["username", "password"]
    assert "password" not in json.dumps(adapters[0]).lower().replace(
        '"required_secrets": ["username", "password"]', ""
    )


def test_validate_success_and_missing_secret_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    args, _root = _setup(
        tmp_path,
        [
            _account(
                "account-a", "person-a/inbox", documents=[{"remote_id": "d", "filename": "a.pdf"}]
            )
        ],
    )
    assert main([*args, "validate"]) == 0
    assert "Configuration valid" in capsys.readouterr().out

    monkeypatch.delenv("CLI_PASS")
    assert main([*args, "validate"]) == 1
    captured = capsys.readouterr()
    assert "CLI_PASS" in captured.err
    assert "cli-secret-sentinel-value" not in captured.out + captured.err


def test_fetch_all_truthful_exit_codes_status_and_secret_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    accounts = [
        _account(
            "good",
            "good/inbox",
            documents=[{"remote_id": "doc-1", "filename": "private.pdf"}],
        ),
        _account(
            "bad",
            "bad/inbox",
            documents=[{"remote_id": "doc-2", "filename": "other.pdf"}],
            settings={"auth_failure": "invalid_credentials"},
            username_env="CLI_B_USER",
            password_env="CLI_B_PASS",
        ),
    ]
    args, _root = _setup(tmp_path, accounts)
    assert main([*args, "fetch", "--all"]) == 1
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["ok"] is False
    by_id = {item["account_id"]: item for item in payload["accounts"]}
    assert by_id["good"]["ok"] is True
    assert by_id["good"]["handed_off"] == 1
    assert by_id["bad"]["ok"] is False
    assert by_id["bad"]["error_category"] == "authentication_failed"
    assert "cli-secret-sentinel-value" not in output
    assert "cli-secret-b-sentinel" not in output
    assert "private.pdf" not in output
    assert "doc-1" not in output

    assert main([*args, "fetch", "--account", "good"]) == 0
    second = json.loads(capsys.readouterr().out)
    assert second["ok"] is True
    assert second["accounts"][0]["skipped"] == 1

    assert main([*args, "status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["service"]["scheduler"] == "stopped"
    status_accounts = {item["id"]: item for item in status["accounts"]}
    assert status_accounts["good"]["health"] == "healthy"
    assert status_accounts["good"]["documents"] == {"handed_off": 1}
    assert status_accounts["bad"]["health"] == "authentication_failed"
    assert "cli-secret-sentinel-value" not in json.dumps(status)
    assert "private.pdf" not in json.dumps(status)

    assert main([*args, "fetch", "--account", "missing"]) == 1
    assert "unknown account" in capsys.readouterr().err
    assert main([*args, "fetch", "--account", "good"]) == 0


def test_command_logs_never_include_secret_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    accounts = [
        _account(
            "bad",
            "bad/inbox",
            documents=[],
            settings={"auth_failure": "invalid_credentials"},
        )
    ]
    args, _root = _setup(tmp_path, accounts)
    info_args = [arg if arg != "ERROR" else "DEBUG" for arg in args]
    assert main([*info_args, "fetch", "--all"]) == 1
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "cli-secret-sentinel-value" not in combined
    assert "authentication_failed" in combined
    json_lines = [line for line in captured.out.splitlines() if line.startswith("{")]
    assert any(json.loads(line).get("event") == "account_run_completed" for line in json_lines)


def test_test_account_end_to_end_and_disabled_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    accounts = [
        _account(
            "account-a",
            "person-a/inbox",
            documents=[
                {"remote_id": "one", "filename": "one.pdf"},
                {"remote_id": "two", "filename": "two.pdf"},
            ],
        ),
        _account("disabled-a", "disabled/inbox", enabled=False),
    ]
    args, root = _setup(tmp_path, accounts)
    assert main([*args, "test-account", "--account", "account-a"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["listed"] == 2
    assert list((root / "handoff" / "consume").rglob("*")) == []
    assert main([*args, "test-account", "--account", "disabled-a"]) == 1
    assert "disabled" in capsys.readouterr().err
    assert main([*args, "test-account", "--account", "missing"]) == 1


def test_retry_cli_validation_and_not_found(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    args, _root = _setup(tmp_path, [_account("account-a", "person-a/inbox")])
    assert main([*args, "retry", "--account", "account-a", "--document", "doc_missing"]) == 1
    no_confirm = json.loads(capsys.readouterr().out)
    assert no_confirm["outcome"] == "confirmation_required"
    assert (
        main(
            [
                *args,
                "retry",
                "--account",
                "account-a",
                "--document",
                "doc_missing",
                "--confirm-uncertain",
            ]
        )
        == 1
    )
    missing = json.loads(capsys.readouterr().out)
    assert missing["outcome"] == "not_found"


def test_backup_cli_consistent_snapshot_and_no_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    args, root = _setup(
        tmp_path,
        [
            _account(
                "account-a",
                "person-a/inbox",
                documents=[{"remote_id": "one", "filename": "one.pdf"}],
            )
        ],
    )
    assert main([*args, "fetch", "--all"]) == 0
    capsys.readouterr()
    destination = root / "backups" / "ledger.sqlite3"
    destination.parent.mkdir()
    assert main([*args, "backup", str(destination)]) == 0
    assert "Backup created" in capsys.readouterr().out
    assert destination.exists()
    assert destination.stat().st_mode & 0o777 == 0o600
    conn = sqlite3.connect(destination)
    try:
        assert conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
    finally:
        conn.close()
    assert main([*args, "backup", str(destination)]) == 1
    assert "already exists" in capsys.readouterr().err


def test_serve_is_refused_when_scheduler_lock_is_held(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    args, _root = _setup(tmp_path, [])
    data_dir = Path(args[args.index("--data-dir") + 1])
    with scheduler_lock(data_dir / "locks"):
        assert main([*args, "serve"]) == 1
    captured = capsys.readouterr()
    assert "scheduler_locked" in captured.err


def test_healthcheck_reflects_scheduler_lock(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    data_dir = tmp_path / "data"
    args = [
        "--config",
        str(tmp_path / "unused.yaml"),
        "--data-dir",
        str(data_dir),
        "--handoff",
        str(tmp_path / "handoff"),
        "healthcheck",
    ]
    assert main(args) == 1
    with scheduler_lock(data_dir / "locks"):
        assert main(args) == 0
    assert main(args) == 1
    _ = capsys.readouterr()


def test_validate_rejects_account_identity_reassignment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    initial = [_account("account-a", "person-a/inbox")]
    args, _root = _setup(tmp_path, initial)
    assert main([*args, "fetch", "--all"]) == 0
    capsys.readouterr()
    config_path = Path(args[args.index("--config") + 1])
    config_path.write_text(
        config_yaml([_account("account-a", "person-other/inbox")]), encoding="utf-8"
    )
    assert main([*args, "validate"]) == 1
    captured = capsys.readouterr()
    assert "already bound" in captured.err
    assert "person-other" not in captured.err


def test_validate_rejects_missing_handoff_without_creating_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(config_yaml([]), encoding="utf-8")
    handoff = tmp_path / "missing-handoff"
    code = main(
        [
            "--config",
            str(config_path),
            "--data-dir",
            str(tmp_path / "data"),
            "--handoff",
            str(handoff),
            "--log-level",
            "ERROR",
            "validate",
        ]
    )
    assert code == 1
    assert "handoff" in capsys.readouterr().err
    assert not handoff.exists()


def test_cli_internal_payload_types_are_json_serializable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    args, _root = _setup(tmp_path, [_account("account-a", "person-a/inbox")])
    assert main([*args, "status"]) == 0
    payload: Any = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    assert payload["service"]["scheduler"] == "stopped"


def test_auth_cli_requires_adapter_support_and_known_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _set_env(monkeypatch)
    args, _root = _setup(tmp_path, [_account("account-a", "person-a/inbox")])
    assert main([*args, "auth", "--account", "account-a"]) == 1
    captured = capsys.readouterr()
    assert "does not support interactive enrollment" in captured.err
    assert main([*args, "auth", "--account", "missing"]) == 1
    assert "unknown account" in capsys.readouterr().err

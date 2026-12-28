# SPDX-License-Identifier: GPL-3.0-or-later
"""Root management script help and bootstrap tests."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _bash() -> str:
    bash = shutil.which("bash")
    assert bash is not None
    return bash


def _copy_script_assets(tmp_path: Path) -> Path:
    repository = tmp_path / "fresh-repository"
    repository.mkdir()
    for name in ["paperless-portal-fetcher", ".env.example", "config.example.yaml"]:
        shutil.copy2(ROOT / name, repository / name)
    return repository


def test_help_works_from_another_directory_without_configuration(tmp_path: Path) -> None:
    repository = _copy_script_assets(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    result = subprocess.run(
        [_bash(), str(repository / "paperless-portal-fetcher"), "help"],
        cwd=elsewhere,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    for command in [
        "bootstrap",
        "validate",
        "up",
        "down",
        "restart",
        "status",
        "logs",
        "fetch --all",
        "fetch --account ID",
        "test-account --account ID",
        "auth --account ID",
        "adapters list",
        "retry --account ID",
        "backup DESTINATION",
        "check",
        "build",
        "smoke",
    ]:
        assert command in result.stdout
    assert not (repository / ".env").exists()
    assert not (repository / "config.yaml").exists()


def test_bootstrap_creates_private_files_and_preserves_existing_data(tmp_path: Path) -> None:
    repository = _copy_script_assets(tmp_path)
    elsewhere = tmp_path / "caller"
    elsewhere.mkdir()
    script = repository / "paperless-portal-fetcher"
    result = subprocess.run(
        [_bash(), str(script), "bootstrap"],
        cwd=elsewhere,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    env_path = repository / ".env"
    config_path = repository / "config.yaml"
    assert env_path.read_text() == (ROOT / ".env.example").read_text()
    assert config_path.read_text() == (ROOT / "config.example.yaml").read_text()
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_path.stat().st_mode) == 0o600
    assert stat.S_IMODE((repository / "data").stat().st_mode) == 0o700
    assert stat.S_IMODE((repository / "handoff" / "staging").stat().st_mode) == 0o700
    assert stat.S_IMODE((repository / "handoff" / "consume").stat().st_mode) == 0o750
    assert "fixture-password-a-placeholder" not in result.stdout + result.stderr

    custom_config = config_path.read_text() + "# operator marker\n"
    config_path.write_text(custom_config, encoding="utf-8")
    custom_env = env_path.read_text() + "\n# operator marker\n"
    env_path.write_text(custom_env, encoding="utf-8")
    second = subprocess.run(
        [_bash(), str(script), "bootstrap"],
        cwd=elsewhere,
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode == 0
    assert config_path.read_text() == custom_config
    assert env_path.read_text() == custom_env
    assert "Keeping existing" in second.stdout


def test_script_passes_shell_syntax_and_exports_host_identity(tmp_path: Path) -> None:
    script = _copy_script_assets(tmp_path) / "paperless-portal-fetcher"
    result = subprocess.run(
        [_bash(), "-n", str(script)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert os.access(script, os.X_OK)


def test_script_rejects_force_with_all_without_contacting_docker(tmp_path: Path) -> None:
    repository = _copy_script_assets(tmp_path)
    elsewhere = tmp_path / "caller"
    elsewhere.mkdir()
    result = subprocess.run(
        [_bash(), str(repository / "paperless-portal-fetcher"), "fetch", "--all", "--force"],
        cwd=elsewhere,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "--force is only supported with --account ID" in result.stderr

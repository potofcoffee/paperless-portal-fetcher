# SPDX-License-Identifier: GPL-3.0-or-later
"""Documentation, example configuration and deployment consistency checks."""

from __future__ import annotations

import re
from pathlib import Path

from paperless_portal_fetcher.adapters import build_default_registry
from paperless_portal_fetcher.core.config import parse_config

ROOT = Path(__file__).resolve().parents[2]


def _dotenv_values(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip().strip("\"'")
    return values


def test_example_configuration_and_env_are_consistent() -> None:
    env_values = _dotenv_values((ROOT / ".env.example").read_text(encoding="utf-8"))
    assert "PAPERLESS_HANDOFF_DIR" in env_values
    assert "FETCHER_STATE_DIR" in env_values
    config = parse_config(
        ROOT / "config.example.yaml",
        environ=env_values,
        registry=build_default_registry(),
    )
    assert config.version == 1
    assert len(config.accounts) == 2
    assert all(account.adapter == "fixture" for account in config.accounts)
    referenced = {
        env_name for account in config.accounts for env_name in account.secret_refs.values()
    }
    assert referenced <= set(env_values)
    assert all(env_values[name] for name in referenced)
    # Synthetic placeholder values only; no production-looking empty credential.
    for name in referenced:
        assert "fixture" in env_values[name]


def test_readme_and_specs_relative_links_resolve() -> None:
    documents = [
        ROOT / "README.md",
        *sorted((ROOT / "docs").rglob("*.md")),
    ]
    link_pattern = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    for document in documents:
        text = document.read_text(encoding="utf-8")
        for raw_target in link_pattern.findall(text):
            target = raw_target.strip().split()[0]
            if target.startswith(("http://", "https://", "#", "mailto:")):
                continue
            path_part = target.split("#", 1)[0]
            if not path_part:
                continue
            resolved = (document.parent / path_part).resolve()
            assert resolved.exists(), f"{document.relative_to(ROOT)} links to missing {target}"


def test_readme_matches_implemented_commands_and_status() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "status: milestones 1" in readme.lower() or "Status:** milestones 1" in readme
    assert "No runnable application" not in readme
    assert "specification phase" not in readme.lower()
    for command in [
        "./paperless-portal-fetcher bootstrap",
        "./paperless-portal-fetcher validate",
        "./paperless-portal-fetcher up",
        "./paperless-portal-fetcher status",
        "./paperless-portal-fetcher check",
        "./paperless-portal-fetcher smoke",
        "./paperless-portal-fetcher backup",
        "./paperless-portal-fetcher retry",
        "./paperless-portal-fetcher auth --account ID",
        "./paperless-portal-fetcher fetch --account ID [--force]",
    ]:
        assert command in readme
    for spec in [
        "docs/specs/architecture.md",
        "docs/specs/adapters.md",
        "docs/specs/configuration.md",
        "docs/specs/delivery.md",
        "docs/specs/operations.md",
        "docs/specs/implementation.md",
        "docs/adapters/fixture.md",
        "docs/adapters/vrk.md",
        "config.vrk.example.yaml",
        "docs/adapters/pfarrverein_wuerttemberg.md",
        "config.pfarrverein_wuerttemberg.example.yaml",
    ]:
        assert (ROOT / spec).exists()


def test_sensitive_runtime_data_is_ignored_by_git_and_docker() -> None:
    gitignore = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for required in [
        ".env",
        "config.yaml",
        "data/",
        "handoff/",
        "*.sqlite3",
        "playwright-report/",
        "*.har",
    ]:
        assert required in gitignore
    for required in [
        ".env",
        ".env.*",
        "config.yaml",
        "data",
        "handoff",
        "playwright-report",
        "*.har",
    ]:
        assert required in dockerignore
    assert "!.env.example" in dockerignore
    assert ".env.example" not in gitignore or ".env.*" in gitignore


def test_container_and_compose_security_baseline() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "USER app" in dockerfile
    assert "ARG UID" in dockerfile and "ARG GID" in dockerfile
    assert "@sha256:" in dockerfile
    assert "EXPOSE" not in dockerfile
    assert "playwright install" in dockerfile
    assert "PLAYWRIGHT_BROWSERS_PATH" in dockerfile
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "env_file:" in compose
    assert ".env" in compose
    assert "no-new-privileges:true" in compose
    assert "cap_drop:" in compose
    assert "read_only: true" in compose
    assert "ports:" not in compose
    assert "privileged:" not in compose
    assert "/var/run/docker.sock" not in compose
    assert "network_mode: host" not in compose
    dev_compose = (ROOT / "compose.dev.yaml").read_text(encoding="utf-8")
    assert "env_file" not in dev_compose
    assert "/data" not in dev_compose
    assert "/handoff" not in dev_compose


def test_ci_uses_the_central_script_for_all_gates() -> None:
    workflow = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    pipeline = ROOT / "paperless-portal-fetcher"
    assert pipeline.exists()
    assert "./paperless-portal-fetcher check" in workflow
    assert "./paperless-portal-fetcher build" in workflow
    assert "./paperless-portal-fetcher smoke" in workflow

# SPDX-License-Identifier: GPL-3.0-or-later
"""Configuration and secret resolution tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from paperless_portal_fetcher.adapters import build_default_registry
from paperless_portal_fetcher.core.config import AppConfig, parse_config
from paperless_portal_fetcher.core.errors import InvalidConfiguration
from paperless_portal_fetcher.core.registry import AdapterRegistry

ENV = {
    "USER_A": "alice",
    "PASS_A": "password-value-a",
    "USER_B": "bob",
    "PASS_B": "password-value-b",
}


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _parse(tmp_path: Path, text: str, env: dict[str, str] | None = None) -> AppConfig:
    return parse_config(
        _write(tmp_path, text),
        environ=env if env is not None else ENV,
        registry=build_default_registry(),
    )


def test_valid_configuration_with_two_accounts(tmp_path: Path) -> None:
    config = _parse(
        tmp_path,
        """
version: 1
defaults:
  interval_seconds: 120
  request_timeout_seconds: 30
  max_document_bytes: 1024
  max_attempts: 2
accounts:
  - id: account-a
    adapter: fixture
    output: person-a/inbox
    secrets:
      username: USER_A
      password: PASS_A
    settings:
      documents:
        - remote_id: doc-1
          filename: invoice.pdf
  - id: account-b
    adapter: fixture
    enabled: false
    output: person-b/inbox
    interval_seconds: 600
    secrets:
      username: USER_B
      password: PASS_B
""",
    )
    assert config.version == 1
    assert len(config.accounts) == 2
    assert config.enabled_accounts()[0].id == "account-a"
    assert config.accounts[0].resolved_secrets["password"] == "password-value-a"
    assert "password-value-a" not in repr(config)
    assert "password-value-a" not in repr(config.accounts[0])
    assert "password-value-a" not in repr(config.accounts[0].resolved_secrets)


def test_defaults_apply_and_overrides_validate(tmp_path: Path) -> None:
    config = _parse(
        tmp_path,
        """
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    secrets:
      username: USER_A
      password: PASS_A
""",
    )
    account = config.accounts[0]
    assert account.interval_seconds == 21600
    assert account.request_timeout_seconds == 60
    assert account.max_document_bytes == 104857600
    assert account.max_attempts == 3
    assert account.enabled is True


def test_disabled_account_does_not_require_present_secret_values(tmp_path: Path) -> None:
    config = _parse(
        tmp_path,
        """
version: 1
accounts:
  - id: disabled-a
    adapter: fixture
    enabled: false
    output: disabled/a
    secrets:
      username: MISSING_USER
      password: MISSING_PASSWORD
""",
        env={},
    )
    account = config.accounts[0]
    assert account.enabled is False
    assert len(account.resolved_secrets) == 0


@pytest.mark.parametrize(
    ("env", "fragment"),
    [
        ({}, "missing environment variable USER_A"),
        ({"USER_A": "", "PASS_A": "x"}, "empty environment variable USER_A"),
        ({"USER_A": "   ", "PASS_A": "x"}, "empty environment variable USER_A"),
        ({"USER_A": "alice"}, "missing environment variable PASS_A"),
    ],
)
def test_missing_or_empty_enabled_secret_references_fail_safely(
    tmp_path: Path, env: dict[str, str], fragment: str
) -> None:
    text = """
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    secrets:
      username: USER_A
      password: PASS_A
"""
    with pytest.raises(InvalidConfiguration) as exc_info:
        _parse(tmp_path, text, env=env)
    message = str(exc_info.value)
    assert fragment in message
    assert "alice" not in message


def test_missing_required_secret_mapping_fails(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="required secret mapping"):
        _parse(
            tmp_path,
            """
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    secrets:
      username: USER_A
""",
        )


def test_undeclared_secret_key_fails(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="undeclared secret"):
        _parse(
            tmp_path,
            """
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    secrets:
      username: USER_A
      password: PASS_A
      token: EXTRA_TOKEN
""",
        )


def test_secret_reference_must_be_valid_environment_name(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="not a valid environment variable name"):
        _parse(
            tmp_path,
            """
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    secrets:
      username: "bad-name"
      password: PASS_A
""",
        )


def test_unknown_adapter_fails(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="unknown adapter"):
        _parse(
            tmp_path,
            """
version: 1
accounts:
  - id: account-a
    adapter: missing_provider
    output: inbox
    secrets:
      username: USER_A
      password: PASS_A
""",
        )


def test_unknown_yaml_keys_fail_everywhere(tmp_path: Path) -> None:
    base = """
version: 1
{}
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    {}
    secrets:
      username: USER_A
      password: PASS_A
"""
    for defaults, account_extra in [
        ("unexpected: true", ""),
        ("", "unexpected: true"),
    ]:
        with pytest.raises(InvalidConfiguration, match="unknown key"):
            _parse(tmp_path, base.format(defaults, account_extra))
    with pytest.raises(InvalidConfiguration, match="unknown key"):
        _parse(
            tmp_path,
            """
version: 1
unknown_top: true
accounts: []
""",
        )


def test_duplicate_account_ids_fail(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="duplicate account ID"):
        _parse(
            tmp_path,
            """
version: 1
accounts:
  - id: same-id
    adapter: fixture
    output: one
    secrets: {username: USER_A, password: PASS_A}
  - id: same-id
    adapter: fixture
    output: two
    secrets: {username: USER_A, password: PASS_A}
""",
        )


def test_duplicate_yaml_keys_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="invalid YAML"):
        _parse(
            tmp_path,
            """
version: 1
version: 1
accounts: []
""",
        )


def test_yaml_anchors_and_aliases_are_rejected(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="invalid YAML"):
        _parse(
            tmp_path,
            """
version: 1
defaults: &defaults
  interval_seconds: 60
accounts: []
""",
        )


def test_duplicate_yaml_key_nested_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="invalid YAML"):
        _parse(
            tmp_path,
            """
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    output: other
    secrets: {username: USER_A, password: PASS_A}
""",
        )


def test_invalid_shapes_and_types_fail(tmp_path: Path) -> None:
    cases = [
        ("version: 2\naccounts: []\n", "version must be 1"),
        ("version: true\naccounts: []\n", "version must be 1"),
        ("version: 1\naccounts: {}\n", "accounts must be a list"),
        ("version: 1\naccounts:\n  - id: A\n", "not a valid account ID"),
        (
            "version: 1\naccounts:\n  - id: account-a\n    adapter: fixture\n"
            "    enabled: 'yes'\n    output: inbox\n"
            "    secrets: {username: U, password: P}\n",
            "enabled must be a boolean",
        ),
        (
            "version: 1\ndefaults:\n  interval_seconds: true\naccounts: []\n",
            "must be an integer",
        ),
        (
            "version: 1\ndefaults:\n  interval_seconds: 5\naccounts: []\n",
            "between 60 and 604800",
        ),
        (
            "version: 1\ndefaults:\n  request_timeout_seconds: 601\naccounts: []\n",
            "between 1 and 600",
        ),
        (
            "version: 1\ndefaults:\n  max_document_bytes: 0\naccounts: []\n",
            "between 1 and 1073741824",
        ),
        (
            "version: 1\ndefaults:\n  max_attempts: 11\naccounts: []\n",
            "between 1 and 10",
        ),
        ("- not-a-mapping\n", "configuration must be a mapping"),
    ]
    for text, fragment in cases:
        with pytest.raises(InvalidConfiguration, match=fragment):
            _parse(tmp_path, text)


def test_unknown_adapter_settings_fail(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="unknown setting"):
        _parse(
            tmp_path,
            """
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    secrets: {username: USER_A, password: PASS_A}
    settings:
      not_a_fixture_option: true
""",
        )


def test_fixture_settings_types_are_strictly_validated(tmp_path: Path) -> None:
    with pytest.raises(InvalidConfiguration, match="expected integer"):
        _parse(
            tmp_path,
            """
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    secrets: {username: USER_A, password: PASS_A}
    settings:
      pagination_size: true
""",
        )
    with pytest.raises(InvalidConfiguration, match="timezone"):
        _parse(
            tmp_path,
            """
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    secrets: {username: USER_A, password: PASS_A}
    settings:
      documents:
        - remote_id: doc-1
          filename: a.pdf
          created_at: "2026-01-01T10:00:00"
""",
        )


@pytest.mark.parametrize(
    "output",
    [
        "/absolute/path",
        "../escape",
        "person/../escape",
        "./relative",
        "person//double",
        "person\\backslash",
        "CON/file",
        "person/file.",
        ".hidden/file",
        "person/bad name",
        "person/trailing/",
        "",
    ],
)
def test_unsafe_output_paths_are_rejected(tmp_path: Path, output: str) -> None:
    with pytest.raises(InvalidConfiguration):
        _parse(
            tmp_path,
            f"""
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: {output!r}
    secrets: {{username: USER_A, password: PASS_A}}
""",
        )


def test_overlapping_output_paths_are_rejected(tmp_path: Path) -> None:
    for first, second in [("person-a/inbox", "person-a/inbox"), ("person-a", "person-a/inbox")]:
        with pytest.raises(InvalidConfiguration, match="outputs overlap"):
            _parse(
                tmp_path,
                f"""
version: 1
accounts:
  - id: account-a
    adapter: fixture
    output: {first}
    secrets: {{username: USER_A, password: PASS_A}}
  - id: account-b
    adapter: fixture
    output: {second}
    secrets: {{username: USER_B, password: PASS_B}}
""",
            )


def test_configuration_file_errors_and_limits(tmp_path: Path) -> None:
    registry = build_default_registry()
    with pytest.raises(InvalidConfiguration, match="not found"):
        parse_config(tmp_path / "missing.yaml", environ=ENV, registry=registry)
    big = tmp_path / "big.yaml"
    big.write_bytes(b"x" * (1_048_576 + 1))
    with pytest.raises(InvalidConfiguration, match="maximum allowed size"):
        parse_config(big, environ=ENV, registry=registry)
    bad_utf8 = tmp_path / "bad.yaml"
    bad_utf8.write_bytes(b"\xff\xfe")
    with pytest.raises(InvalidConfiguration, match="UTF-8"):
        parse_config(bad_utf8, environ=ENV, registry=registry)
    deep = _write(tmp_path, "version: 1\n" + "a: " + "[" * 25 + "]" * 25 + "\n")
    with pytest.raises(InvalidConfiguration):
        parse_config(deep, environ=ENV, registry=registry)


def test_adapter_minimum_interval_configuration_and_defaults(tmp_path: Path) -> None:
    config = _parse(
        tmp_path,
        """
version: 1
defaults:
  interval_seconds: 600
adapters:
  fixture:
    minimum_interval_seconds: 3600
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    intervals_seconds: 0
    secrets: {username: USER_A, password: PASS_A}
""".replace("    intervals_seconds: 0\n", ""),
    )
    account = config.accounts[0]
    assert account.adapter_minimum_interval_seconds == 3600
    assert account.scheduled_interval_seconds == 3600
    assert config.minimum_interval_for("fixture") == 3600
    assert config.minimum_interval_for("vrk") == 86400

    longer = _parse(
        tmp_path,
        """
version: 1
defaults:
  interval_seconds: 7200
adapters:
  fixture:
    minimum_interval_seconds: 3600
accounts:
  - id: account-a
    adapter: fixture
    output: inbox
    secrets: {username: USER_A, password: PASS_A}
""",
    )
    assert longer.accounts[0].scheduled_interval_seconds == 7200

    vrk_default = _parse(
        tmp_path,
        """
version: 1
accounts:
  - id: vrk-account
    adapter: vrk
    output: vrk/inbox
    secrets: {username: USER_A, password: PASS_A}
""",
    )
    assert vrk_default.accounts[0].adapter_minimum_interval_seconds == 86400
    assert vrk_default.accounts[0].scheduled_interval_seconds == 86400

    vrk_reduced = _parse(
        tmp_path,
        """
version: 1
adapters:
  vrk:
    minimum_interval_seconds: 43200
accounts:
  - id: vrk-account
    adapter: vrk
    output: vrk/inbox
    secrets: {username: USER_A, password: PASS_A}
    settings:
      sources: [mailbox, claims]
""",
    )
    assert vrk_reduced.accounts[0].adapter_minimum_interval_seconds == 43200
    assert vrk_reduced.accounts[0].settings["sources"] == ("mailbox", "claims")


@pytest.mark.parametrize(
    ("adapters_block", "fragment"),
    [
        ("adapters: []\n", "must be a mapping"),
        (
            "adapters:\n  unknown_adapter:\n    minimum_interval_seconds: 60\n",
            "unknown adapter",
        ),
        (
            "adapters:\n  fixture:\n    unexpected: true\n",
            "unknown key",
        ),
        (
            "adapters:\n  fixture:\n    minimum_interval_seconds: 0\n",
            "positive integer",
        ),
        (
            "adapters:\n  fixture:\n    minimum_interval_seconds: -5\n",
            "positive integer",
        ),
        (
            "adapters:\n  fixture:\n    minimum_interval_seconds: true\n",
            "positive integer",
        ),
        (
            "adapters:\n  fixture:\n    minimum_interval_seconds: '60'\n",
            "positive integer",
        ),
        (
            "adapters:\n  Bad-Key:\n    minimum_interval_seconds: 60\n",
            "valid adapter IDs",
        ),
    ],
)
def test_invalid_adapter_timing_configuration_fails_before_accounts(
    tmp_path: Path, adapters_block: str, fragment: str
) -> None:
    with pytest.raises(InvalidConfiguration, match=fragment):
        _parse(
            tmp_path,
            f"""
version: 1
{adapters_block}
accounts: []
""",
        )


def test_mandatory_provider_minimum_cannot_be_undercut(tmp_path: Path) -> None:
    from paperless_portal_fetcher.adapters.fixture import FixtureAdapter

    class LimitedFixture(FixtureAdapter):
        adapter_id = "limited"
        description = "Limited test adapter."
        minimum_interval_seconds = 200
        mandatory_minimum_interval_seconds = 100

    registry = AdapterRegistry()
    registry.register(LimitedFixture)
    text = """
version: 1
adapters:
  limited:
    minimum_interval_seconds: {value}
accounts:
  - id: account-a
    adapter: limited
    output: inbox
    secrets: {{username: USER_A, password: PASS_A}}
"""
    with pytest.raises(InvalidConfiguration, match="mandatory"):
        parse_config(
            _write(tmp_path, text.format(value=50)),
            environ=ENV,
            registry=registry,
        )
    accepted = parse_config(
        _write(tmp_path, text.format(value=150)),
        environ=ENV,
        registry=registry,
    )
    assert accepted.accounts[0].adapter_minimum_interval_seconds == 150


def test_vrk_sources_validation(tmp_path: Path) -> None:
    def vrk_config(sources: str) -> str:
        return f"""
version: 1
accounts:
  - id: vrk-account
    adapter: vrk
    output: vrk/inbox
    secrets: {{username: USER_A, password: PASS_A}}
    settings:
      sources: {sources}
"""

    default = _parse(
        tmp_path,
        """
version: 1
accounts:
  - id: vrk-account
    adapter: vrk
    output: vrk/inbox
    secrets: {username: USER_A, password: PASS_A}
""",
    )
    assert default.accounts[0].settings["sources"] == ("mailbox", "contracts", "claims")
    subset = _parse(tmp_path, vrk_config("[claims, mailbox]"))
    assert subset.accounts[0].settings["sources"] == ("claims", "mailbox")
    for sources, fragment in [
        ("[]", "too few items"),
        ("[mailbox, mailbox]", "must be unique"),
        ("[mailbox, unknown]", "not one of the allowed options"),
        ("[mailbox, contracts, claims, mailbox]", "too many items"),
    ]:
        with pytest.raises(InvalidConfiguration, match=fragment):
            _parse(tmp_path, vrk_config(sources))


def test_pfarrverein_sources_validation(tmp_path: Path) -> None:
    def pfarr_config(sources: str | None) -> str:
        settings = "" if sources is None else f"    settings:\n      sources: {sources}\n"
        return f"""
version: 1
accounts:
  - id: membership-a
    adapter: pfarrverein_wuerttemberg
    enabled: false
    output: pfarr/inbox
    secrets: {{username: USER_A, password: PASS_A}}
{settings}"""

    default = _parse(tmp_path, pfarr_config(None))
    assert default.accounts[0].settings["sources"] == (
        "inbox",
        "personal_downloads",
        "disease_aid",
        "document_center",
    )
    subset = _parse(tmp_path, pfarr_config("[inbox, disease_aid]"))
    assert subset.accounts[0].settings["sources"] == ("inbox", "disease_aid")
    archive = _parse(tmp_path, pfarr_config("[archive]"))
    assert archive.accounts[0].settings["sources"] == ("archive",)
    for sources, fragment in [
        ("[]", "too few items"),
        ("[inbox, inbox]", "must be unique"),
        ("[inbox, unknown]", "not one of the allowed options"),
        (
            "[inbox, personal_downloads, disease_aid, document_center, archive, inbox]",
            "too many items",
        ),
    ]:
        with pytest.raises(InvalidConfiguration, match=fragment):
            _parse(tmp_path, pfarr_config(sources))

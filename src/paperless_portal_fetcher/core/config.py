# SPDX-License-Identifier: GPL-3.0-or-later
"""Strict configuration v1 loading, secret reference resolution and validation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from yaml.events import AliasEvent

from .errors import InvalidConfiguration
from .models import SecretMap
from .registry import AdapterRegistry
from .settings_schema import (
    SettingsValidationError,
    freeze_object_mapping,
    validate_settings,
)

MAX_CONFIG_BYTES = 1_048_576
MAX_YAML_DEPTH = 20
MAX_YAML_NODES = 20_000

ACCOUNT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
ADAPTER_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,62}$")
ENV_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
PATH_COMPONENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RESERVED_PATH_COMPONENTS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
    }
)

_MIN_INTERVAL_SECONDS = 60
_MAX_INTERVAL_SECONDS = 604_800
_MIN_TIMEOUT_SECONDS = 1
_MAX_TIMEOUT_SECONDS = 600
_MIN_DOCUMENT_BYTES = 1
_MAX_DOCUMENT_BYTES = 1_073_741_824
_MIN_ATTEMPTS = 1
_MAX_ATTEMPTS = 10

_DEFAULT_KEYS = frozenset(
    {
        "interval_seconds",
        "request_timeout_seconds",
        "max_document_bytes",
        "max_attempts",
    }
)
_ACCOUNT_KEYS = _DEFAULT_KEYS | frozenset(
    {"id", "adapter", "enabled", "output", "secrets", "settings"}
)
_ADAPTER_CONFIG_KEYS = frozenset({"minimum_interval_seconds"})
_TOP_LEVEL_KEYS = frozenset({"version", "defaults", "adapters", "accounts"})


class _StrictYamlLoader(yaml.SafeLoader):
    """Safe YAML loader that rejects duplicate keys and aliases/anchors."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(AliasEvent):
            raise yaml.composer.ComposerError(
                None,
                None,
                "YAML aliases are not supported",
                self.peek_event().start_mark,  # type: ignore[no-untyped-call]
            )
        event = self.peek_event()  # type: ignore[no-untyped-call]
        if getattr(event, "anchor", None) is not None:
            raise yaml.composer.ComposerError(
                None, None, "YAML anchors are not supported", event.start_mark
            )
        return super().compose_node(parent, index)


def _construct_mapping(
    loader: _StrictYamlLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[str, object]:
    loader.flatten_mapping(node)
    mapping: dict[str, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise yaml.constructor.ConstructorError(
                None, None, "mapping keys must be strings", key_node.start_mark
            )
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                None, None, "duplicate YAML key", key_node.start_mark
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictYamlLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
)


def _check_yaml_shape(value: object, *, depth: int = 0, counter: list[int] | None = None) -> None:
    if counter is None:
        counter = [0]
    if depth > MAX_YAML_DEPTH:
        raise InvalidConfiguration("configuration nesting is too deep")
    counter[0] += 1
    if counter[0] > MAX_YAML_NODES:
        raise InvalidConfiguration("configuration contains too many nodes")
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                raise InvalidConfiguration("configuration keys must be strings")
            _check_yaml_shape(item, depth=depth + 1, counter=counter)
    elif isinstance(value, list):
        for item in value:
            _check_yaml_shape(item, depth=depth + 1, counter=counter)
    elif isinstance(value, (str, int, float, bool)) or value is None:
        return
    else:
        raise InvalidConfiguration("configuration contains an unsupported value type")


@dataclass(frozen=True)
class Defaults:
    interval_seconds: int = 21_600
    request_timeout_seconds: int = 60
    max_document_bytes: int = 104_857_600
    max_attempts: int = 3


@dataclass(frozen=True)
class AccountConfig:
    id: str
    adapter: str
    enabled: bool
    output: str
    secret_refs: Mapping[str, str]
    resolved_secrets: SecretMap = field(repr=False)
    settings: Mapping[str, object]
    interval_seconds: int
    request_timeout_seconds: int
    max_document_bytes: int
    max_attempts: int
    adapter_minimum_interval_seconds: int | None = None

    @property
    def scheduled_interval_seconds(self) -> int:
        if self.adapter_minimum_interval_seconds is None:
            return self.interval_seconds
        return max(self.interval_seconds, self.adapter_minimum_interval_seconds)


@dataclass(frozen=True)
class AppConfig:
    version: int
    defaults: Defaults
    accounts: tuple[AccountConfig, ...]
    adapter_minimum_intervals: Mapping[str, int | None] = field(
        default_factory=lambda: MappingProxyType({})
    )

    def account(self, account_id: str) -> AccountConfig | None:
        for account in self.accounts:
            if account.id == account_id:
                return account
        return None

    def enabled_accounts(self) -> tuple[AccountConfig, ...]:
        return tuple(account for account in self.accounts if account.enabled)

    def minimum_interval_for(self, adapter_id: str) -> int | None:
        return self.adapter_minimum_intervals.get(adapter_id)

    def __repr__(self) -> str:
        return (
            f"AppConfig(version={self.version!r}, defaults={self.defaults!r}, "
            f"accounts={[account.id for account in self.accounts]!r})"
        )


def _expect_mapping(value: object, path: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise InvalidConfiguration(f"{path} must be a mapping")
    return value


def _check_unknown_keys(mapping: Mapping[str, object], allowed: frozenset[str], path: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise InvalidConfiguration(f"{path} has unknown key(s): {', '.join(unknown)}")


def _require_int(
    mapping: Mapping[str, object],
    key: str,
    path: str,
    *,
    minimum: int,
    maximum: int,
    default: int | None = None,
) -> int:
    if key not in mapping:
        if default is None:
            raise InvalidConfiguration(f"{path}.{key} is required")
        return default
    value = mapping[key]
    if not isinstance(value, int) or isinstance(value, bool):
        raise InvalidConfiguration(f"{path}.{key} must be an integer")
    if value < minimum or value > maximum:
        raise InvalidConfiguration(f"{path}.{key} must be between {minimum} and {maximum}")
    return value


def _require_string(mapping: Mapping[str, object], key: str, path: str) -> str:
    if key not in mapping:
        raise InvalidConfiguration(f"{path}.{key} is required")
    value = mapping[key]
    if not isinstance(value, str) or not value:
        raise InvalidConfiguration(f"{path}.{key} must be a non-empty string")
    return value


def _validate_output_path(output: str, path: str) -> str:
    if "\\" in output or "\x00" in output or any(ord(char) < 32 for char in output):
        raise InvalidConfiguration(f"{path} contains unsafe characters")
    if output.startswith("/") or output.endswith("/"):
        raise InvalidConfiguration(f"{path} must be a relative path without trailing slash")
    if len(output) > 255:
        raise InvalidConfiguration(f"{path} is too long")
    components = output.split("/")
    for component in components:
        if component in ("", ".", ".."):
            raise InvalidConfiguration(f"{path} contains traversal or empty path components")
        if PATH_COMPONENT_PATTERN.fullmatch(component) is None:
            raise InvalidConfiguration(f"{path} contains an unsafe path component")
        if component.endswith("."):
            raise InvalidConfiguration(f"{path} contains an unsafe path component")
        stem = component.split(".", 1)[0].upper()
        if stem in RESERVED_PATH_COMPONENTS:
            raise InvalidConfiguration(f"{path} contains a reserved path component")
    return "/".join(components)


def _validate_secrets(
    raw_secrets: object,
    *,
    account_id: str,
    descriptor_required: tuple[str, ...],
    descriptor_optional: tuple[str, ...],
    enabled: bool,
    environ: Mapping[str, str],
) -> tuple[Mapping[str, str], SecretMap]:
    path = f"accounts.{account_id}.secrets"
    if raw_secrets is None:
        secrets_map: Mapping[str, object] = {}
    else:
        secrets_map = _expect_mapping(raw_secrets, path)
    declared = set(descriptor_required) | set(descriptor_optional)
    unknown = sorted(set(secrets_map) - declared)
    if unknown:
        raise InvalidConfiguration(
            f"{path} contains undeclared secret key(s): {', '.join(unknown)}"
        )
    refs: dict[str, str] = {}
    for key, value in secrets_map.items():
        if not isinstance(value, str) or not value:
            raise InvalidConfiguration(f"{path}.{key} must reference an environment variable name")
        if ENV_NAME_PATTERN.fullmatch(value) is None:
            raise InvalidConfiguration(f"{path}.{key} is not a valid environment variable name")
        refs[key] = value
    for required in descriptor_required:
        if required not in refs:
            raise InvalidConfiguration(f"{path} is missing required secret mapping {required!r}")
    resolved: dict[str, str] = {}
    if enabled:
        for name, env_name in refs.items():
            if env_name not in environ:
                raise InvalidConfiguration(
                    f"account {account_id!r} secret {name!r} references missing "
                    f"environment variable {env_name}"
                )
            value = environ[env_name]
            if not isinstance(value, str) or value.strip() == "":
                raise InvalidConfiguration(
                    f"account {account_id!r} secret {name!r} references empty "
                    f"environment variable {env_name}"
                )
            resolved[name] = value
    return MappingProxyType(refs), SecretMap(resolved)


def _outputs_overlap(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
    common = min(len(first), len(second))
    return first[:common] == second[:common]


def _parse_account(
    raw_account: object,
    *,
    index: int,
    defaults: Defaults,
    registry: AdapterRegistry,
    environ: Mapping[str, str],
    adapter_minimums: Mapping[str, int | None],
) -> AccountConfig:
    raw = _expect_mapping(raw_account, f"accounts[{index}]")
    path = f"accounts[{index}]"
    _check_unknown_keys(raw, _ACCOUNT_KEYS, path)

    account_id = _require_string(raw, "id", path)
    if ACCOUNT_ID_PATTERN.fullmatch(account_id) is None:
        raise InvalidConfiguration(f"{path}.id is not a valid account ID")
    path = f"accounts.{account_id}"
    adapter_id = _require_string(raw, "adapter", path)
    if ADAPTER_ID_PATTERN.fullmatch(adapter_id) is None:
        raise InvalidConfiguration(f"{path}.adapter is not a valid adapter ID")
    if not registry.has(adapter_id):
        raise InvalidConfiguration(f"{path}.adapter references unknown adapter {adapter_id!r}")
    descriptor = registry.descriptor(adapter_id)

    enabled_raw = raw.get("enabled", True)
    if not isinstance(enabled_raw, bool):
        raise InvalidConfiguration(f"{path}.enabled must be a boolean")
    enabled = enabled_raw

    output_raw = _require_string(raw, "output", path)
    output = _validate_output_path(output_raw, f"{path}.output")

    secrets_refs, resolved_secrets = _validate_secrets(
        raw.get("secrets"),
        account_id=account_id,
        descriptor_required=descriptor.required_secrets,
        descriptor_optional=descriptor.optional_secrets,
        enabled=enabled,
        environ=environ,
    )

    raw_settings = raw.get("settings", {})
    settings_map = _expect_mapping(raw_settings, f"{path}.settings")
    try:
        validated_settings = validate_settings(
            descriptor.settings_schema,
            settings_map,
            path=f"{path}.settings",
        )
    except SettingsValidationError as exc:
        raise InvalidConfiguration(str(exc)) from exc
    frozen_settings = freeze_object_mapping(validated_settings)

    return AccountConfig(
        id=account_id,
        adapter=adapter_id,
        enabled=enabled,
        output=output,
        secret_refs=secrets_refs,
        resolved_secrets=resolved_secrets,
        settings=frozen_settings,
        interval_seconds=_require_int(
            raw,
            "interval_seconds",
            path,
            minimum=_MIN_INTERVAL_SECONDS,
            maximum=_MAX_INTERVAL_SECONDS,
            default=defaults.interval_seconds,
        ),
        request_timeout_seconds=_require_int(
            raw,
            "request_timeout_seconds",
            path,
            minimum=_MIN_TIMEOUT_SECONDS,
            maximum=_MAX_TIMEOUT_SECONDS,
            default=defaults.request_timeout_seconds,
        ),
        max_document_bytes=_require_int(
            raw,
            "max_document_bytes",
            path,
            minimum=_MIN_DOCUMENT_BYTES,
            maximum=_MAX_DOCUMENT_BYTES,
            default=defaults.max_document_bytes,
        ),
        max_attempts=_require_int(
            raw,
            "max_attempts",
            path,
            minimum=_MIN_ATTEMPTS,
            maximum=_MAX_ATTEMPTS,
            default=defaults.max_attempts,
        ),
        adapter_minimum_interval_seconds=adapter_minimums.get(adapter_id),
    )


def parse_config(
    config_path: Path,
    *,
    environ: Mapping[str, str],
    registry: AdapterRegistry,
) -> AppConfig:
    """Load and validate a configuration file without network access."""

    try:
        raw_bytes = config_path.read_bytes()
    except FileNotFoundError as exc:
        raise InvalidConfiguration(f"configuration file not found: {config_path}") from exc
    except OSError as exc:
        raise InvalidConfiguration("configuration file could not be read") from exc
    if len(raw_bytes) > MAX_CONFIG_BYTES:
        raise InvalidConfiguration("configuration file exceeds the maximum allowed size")
    try:
        parsed = yaml.load(
            raw_bytes.decode("utf-8"),
            Loader=_StrictYamlLoader,  # noqa: S506 - strict SafeLoader subclass
        )
    except UnicodeDecodeError as exc:
        raise InvalidConfiguration("configuration file must be valid UTF-8") from exc
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        if mark is not None:
            raise InvalidConfiguration(f"invalid YAML near line {mark.line + 1}") from exc
        raise InvalidConfiguration("invalid YAML configuration") from exc
    _check_yaml_shape(parsed)

    top = _expect_mapping(parsed, "configuration")
    _check_unknown_keys(top, _TOP_LEVEL_KEYS, "configuration")
    version = top.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version != 1:
        raise InvalidConfiguration("configuration version must be 1")

    raw_defaults = _expect_mapping(top.get("defaults", {}), "defaults")
    _check_unknown_keys(raw_defaults, _DEFAULT_KEYS, "defaults")
    defaults = Defaults(
        interval_seconds=_require_int(
            raw_defaults,
            "interval_seconds",
            "defaults",
            minimum=_MIN_INTERVAL_SECONDS,
            maximum=_MAX_INTERVAL_SECONDS,
            default=21_600,
        ),
        request_timeout_seconds=_require_int(
            raw_defaults,
            "request_timeout_seconds",
            "defaults",
            minimum=_MIN_TIMEOUT_SECONDS,
            maximum=_MAX_TIMEOUT_SECONDS,
            default=60,
        ),
        max_document_bytes=_require_int(
            raw_defaults,
            "max_document_bytes",
            "defaults",
            minimum=_MIN_DOCUMENT_BYTES,
            maximum=_MAX_DOCUMENT_BYTES,
            default=104_857_600,
        ),
        max_attempts=_require_int(
            raw_defaults,
            "max_attempts",
            "defaults",
            minimum=_MIN_ATTEMPTS,
            maximum=_MAX_ATTEMPTS,
            default=3,
        ),
    )

    adapter_minimums: dict[str, int | None] = {
        descriptor.adapter_id: descriptor.minimum_interval_seconds
        for descriptor in registry.descriptors()
    }
    raw_adapters = top.get("adapters", {})
    adapters_map = _expect_mapping(raw_adapters, "adapters")
    for adapter_key, raw_adapter_config in adapters_map.items():
        if not isinstance(adapter_key, str) or ADAPTER_ID_PATTERN.fullmatch(adapter_key) is None:
            raise InvalidConfiguration("adapters keys must be valid adapter IDs")
        if not registry.has(adapter_key):
            raise InvalidConfiguration(f"adapters references unknown adapter {adapter_key!r}")
        adapter_path = f"adapters.{adapter_key}"
        adapter_config = _expect_mapping(raw_adapter_config, adapter_path)
        _check_unknown_keys(adapter_config, _ADAPTER_CONFIG_KEYS, adapter_path)
        descriptor = registry.descriptor(adapter_key)
        configured_minimum = adapter_config.get("minimum_interval_seconds")
        if configured_minimum is not None:
            if (
                not isinstance(configured_minimum, int)
                or isinstance(configured_minimum, bool)
                or configured_minimum <= 0
            ):
                raise InvalidConfiguration(
                    f"{adapter_path}.minimum_interval_seconds must be a positive integer"
                )
            if configured_minimum > _MAX_INTERVAL_SECONDS:
                raise InvalidConfiguration(
                    f"{adapter_path}.minimum_interval_seconds must be between 1 "
                    f"and {_MAX_INTERVAL_SECONDS}"
                )
            mandatory = descriptor.mandatory_minimum_interval_seconds
            if mandatory is not None and configured_minimum < mandatory:
                raise InvalidConfiguration(
                    f"{adapter_path}.minimum_interval_seconds is below the mandatory "
                    "provider minimum"
                )
            adapter_minimums[adapter_key] = configured_minimum
        elif (
            adapter_minimums.get(adapter_key) is None
            and descriptor.mandatory_minimum_interval_seconds is not None
        ):
            adapter_minimums[adapter_key] = descriptor.mandatory_minimum_interval_seconds

    raw_accounts = top.get("accounts", [])
    if not isinstance(raw_accounts, list):
        raise InvalidConfiguration("accounts must be a list")
    accounts: list[AccountConfig] = []
    seen_ids: set[str] = set()
    for index, raw_account in enumerate(raw_accounts):
        account = _parse_account(
            raw_account,
            index=index,
            defaults=defaults,
            registry=registry,
            environ=environ,
            adapter_minimums=adapter_minimums,
        )
        if account.id in seen_ids:
            raise InvalidConfiguration(f"duplicate account ID {account.id!r}")
        seen_ids.add(account.id)
        accounts.append(account)

    for first_index, first in enumerate(accounts):
        first_parts = tuple(first.output.split("/"))
        for second in accounts[first_index + 1 :]:
            if _outputs_overlap(first_parts, tuple(second.output.split("/"))):
                raise InvalidConfiguration(
                    f"account outputs overlap between {first.id!r} and {second.id!r}"
                )

    return AppConfig(
        version=1,
        defaults=defaults,
        accounts=tuple(accounts),
        adapter_minimum_intervals=MappingProxyType(adapter_minimums),
    )

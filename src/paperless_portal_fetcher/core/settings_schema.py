# SPDX-License-Identifier: GPL-3.0-or-later
"""Small, strict JSON-Schema-like validator for adapter settings."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from types import MappingProxyType
from typing import Any


class SettingsValidationError(ValueError):
    """A settings value does not match its adapter's declared schema."""


def _type_name(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, Mapping):
        return "object"
    return type(value).__name__


def _matches_type(value: object, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, (list, tuple))
    if expected == "object":
        return isinstance(value, Mapping)
    raise SettingsValidationError(f"unsupported schema type {expected!r}")


def _validate_node(schema: Mapping[str, Any], value: object, path: str) -> object:
    allowed_keywords = {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "minItems",
        "maxItems",
        "uniqueItems",
        "minLength",
        "maxLength",
        "pattern",
        "enum",
        "minimum",
        "maximum",
        "default",
        "format",
        "description",
        "title",
    }
    unknown_keywords = set(schema) - allowed_keywords
    if unknown_keywords:
        raise SettingsValidationError(
            f"schema error at {path}: unsupported keyword(s) {sorted(unknown_keywords)!r}"
        )

    raw_type = schema.get("type", "object")
    if isinstance(raw_type, str):
        types = (raw_type,)
    elif isinstance(raw_type, list) and all(isinstance(item, str) for item in raw_type):
        types = tuple(raw_type)
    else:
        raise SettingsValidationError(f"schema error at {path}: invalid type declaration")

    if not any(_matches_type(value, expected) for expected in types):
        expected_text = " or ".join(types)
        raise SettingsValidationError(f"{path}: expected {expected_text}, got {_type_name(value)}")

    if "enum" in schema:
        enum_values = schema["enum"]
        if not isinstance(enum_values, list):
            raise SettingsValidationError(f"schema error at {path}: enum must be a list")
        if not any(type(value) is type(item) and value == item for item in enum_values):
            raise SettingsValidationError(f"{path}: value is not one of the allowed options")

    if isinstance(value, str):
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and len(value) < min_length:
            raise SettingsValidationError(f"{path}: string is too short")
        max_length = schema.get("maxLength")
        if isinstance(max_length, int) and len(value) > max_length:
            raise SettingsValidationError(f"{path}: string is too long")
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and re.search(pattern, value) is None:
            raise SettingsValidationError(f"{path}: string does not match required pattern")
        if schema.get("format") == "date-time":
            try:
                parsed = datetime.fromisoformat(value)
            except ValueError as exc:
                raise SettingsValidationError(f"{path}: invalid RFC 3339 date-time") from exc
            if parsed.tzinfo is None or parsed.utcoffset() is None:
                raise SettingsValidationError(f"{path}: date-time must include a timezone")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if not math.isfinite(float(value)):
            raise SettingsValidationError(f"{path}: number must be finite")
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and value < minimum:
            raise SettingsValidationError(f"{path}: number is below the minimum")
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and value > maximum:
            raise SettingsValidationError(f"{path}: number is above the maximum")

    if isinstance(value, (list, tuple)):
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            raise SettingsValidationError(f"{path}: array has too few items")
        max_items = schema.get("maxItems")
        if isinstance(max_items, int) and len(value) > max_items:
            raise SettingsValidationError(f"{path}: array has too many items")
        if schema.get("uniqueItems") is True:
            seen: list[object] = []
            for item in value:
                if any(type(item) is type(existing) and item == existing for existing in seen):
                    raise SettingsValidationError(f"{path}: array items must be unique")
                seen.append(item)
        item_schema = schema.get("items")
        if item_schema is not None:
            if not isinstance(item_schema, Mapping):
                raise SettingsValidationError(f"schema error at {path}: items must be an object")
            return [
                _validate_node(item_schema, item, f"{path}[{index}]")
                for index, item in enumerate(value)
            ]

    if isinstance(value, Mapping):
        properties_raw = schema.get("properties", {})
        if not isinstance(properties_raw, Mapping):
            raise SettingsValidationError(f"schema error at {path}: properties must be an object")
        properties: dict[str, Mapping[str, Any]] = {}
        for key, prop_schema in properties_raw.items():
            if not isinstance(key, str) or not isinstance(prop_schema, Mapping):
                raise SettingsValidationError(f"schema error at {path}: invalid property schema")
            properties[key] = prop_schema

        required_raw = schema.get("required", [])
        if not isinstance(required_raw, (list, tuple)) or not all(
            isinstance(item, str) for item in required_raw
        ):
            raise SettingsValidationError(f"schema error at {path}: required must be a string list")
        for required_key in required_raw:
            if required_key not in value:
                raise SettingsValidationError(f"{path}.{required_key}: required setting is missing")

        additional = schema.get("additionalProperties", False)
        if additional is not False:
            # Adapters must declare every accepted key explicitly.
            raise SettingsValidationError(
                f"schema error at {path}: additionalProperties must be false"
            )

        result: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise SettingsValidationError(f"{path}: object keys must be strings")
            if key not in properties:
                raise SettingsValidationError(f"{path}.{key}: unknown setting")
            result[key] = _validate_node(properties[key], item, f"{path}.{key}")
        for key, prop_schema in properties.items():
            if key not in result and "default" in prop_schema:
                default = prop_schema["default"]
                result[key] = _validate_node(prop_schema, default, f"{path}.{key}")
        return result

    return value


def validate_settings(
    schema: Mapping[str, Any],
    settings: Mapping[str, object],
    *,
    path: str = "settings",
) -> dict[str, object]:
    """Validate settings against a declared schema, filling schema defaults."""

    if schema.get("type") != "object":
        raise SettingsValidationError("schema error: adapter settings schema must be an object")
    validated = _validate_node(schema, settings, path)
    if not isinstance(validated, dict):
        raise SettingsValidationError(f"{path}: expected object")
    return validated


def freeze_settings(value: object) -> object:
    """Recursively convert validated JSON-like settings to immutable containers."""

    if isinstance(value, Mapping):
        frozen: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise SettingsValidationError("settings object keys must be strings")
            frozen[key] = freeze_settings(item)
        return MappingProxyType(frozen)
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return tuple(freeze_settings(item) for item in value)
    return value


def freeze_object_mapping(value: Mapping[str, object]) -> Mapping[str, object]:
    frozen = freeze_settings(value)
    if not isinstance(frozen, Mapping):
        raise SettingsValidationError("settings must be an object")
    return frozen

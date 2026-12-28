# SPDX-License-Identifier: GPL-3.0-or-later
"""Settings schema validation and immutable freezing tests."""

from __future__ import annotations

from types import MappingProxyType

import pytest

from paperless_portal_fetcher.core.settings_schema import (
    SettingsValidationError,
    freeze_object_mapping,
    validate_settings,
)

SCHEMA: dict[str, object] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["name"],
    "properties": {
        "name": {"type": "string", "minLength": 2, "pattern": "^[a-z]+$"},
        "count": {"type": "integer", "minimum": 1, "maximum": 5, "default": 3},
        "ratio": {"type": "number", "minimum": 0.5},
        "enabled": {"type": "boolean", "default": False},
        "mode": {"type": "string", "enum": ["a", "b"]},
        "when": {"type": "string", "format": "date-time"},
        "items": {
            "type": "array",
            "minItems": 1,
            "maxItems": 2,
            "items": {"type": "string"},
        },
    },
}


def test_validates_defaults_and_nested_values() -> None:
    result = validate_settings(
        SCHEMA,
        {
            "name": "alpha",
            "ratio": 1,
            "mode": "a",
            "when": "2026-01-01T10:00:00+01:00",
            "items": ["one"],
        },
    )
    assert result["count"] == 3
    assert result["enabled"] is False
    assert result["items"] == ["one"]


@pytest.mark.parametrize(
    ("settings", "fragment"),
    [
        ({}, "name: required setting is missing"),
        ({"name": "Aaa"}, "does not match required pattern"),
        ({"name": "a"}, "too short"),
        ({"name": "alpha", "count": True}, "expected integer"),
        ({"name": "alpha", "count": 0}, "below the minimum"),
        ({"name": "alpha", "count": 6}, "above the maximum"),
        ({"name": "alpha", "ratio": float("nan")}, "expected number"),
        ({"name": "alpha", "mode": "c"}, "not one of the allowed options"),
        ({"name": "alpha", "when": "2026-01-01T10:00:00"}, "timezone"),
        ({"name": "alpha", "items": []}, "too few items"),
        ({"name": "alpha", "items": ["a", "b", "c"]}, "too many items"),
        ({"name": "alpha", "items": ["a", 3]}, "expected string"),
        ({"name": "alpha", "extra": 1}, "unknown setting"),
    ],
)
def test_invalid_settings_are_rejected_without_echoing_values(
    settings: dict[str, object], fragment: str
) -> None:
    with pytest.raises(SettingsValidationError) as exc_info:
        validate_settings(SCHEMA, settings)
    assert fragment in str(exc_info.value)
    assert "secret-value" not in str(exc_info.value)


def test_freeze_settings_is_deep_and_immutable() -> None:
    frozen = freeze_object_mapping({"nested": {"items": [1, {"key": "value"}]}})
    assert isinstance(frozen, MappingProxyType)
    nested = frozen["nested"]
    assert isinstance(nested, MappingProxyType)
    items = nested["items"]
    assert isinstance(items, tuple)
    assert isinstance(items[1], MappingProxyType)
    with pytest.raises(TypeError):
        frozen["new"] = 1  # type: ignore[index]
    with pytest.raises(TypeError):
        nested["new"] = 1  # type: ignore[index]


def test_schema_errors_are_reported() -> None:
    with pytest.raises(SettingsValidationError, match="unsupported keyword"):
        validate_settings({"type": "object", "additionalProperties": False, "unknown": 1}, {})
    with pytest.raises(SettingsValidationError, match="must be an object"):
        validate_settings({"type": "not-a-type"}, {})
    with pytest.raises(SettingsValidationError, match="additionalProperties"):
        validate_settings({"type": "object", "properties": {}, "additionalProperties": True}, {})


def test_unique_items_is_enforced() -> None:
    schema: dict[str, object] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "items": {"type": "array", "uniqueItems": True, "items": {"type": "string"}}
        },
    }
    assert validate_settings(schema, {"items": ["a", "b"]}) == {"items": ["a", "b"]}
    with pytest.raises(SettingsValidationError, match="must be unique"):
        validate_settings(schema, {"items": ["a", "a"]})

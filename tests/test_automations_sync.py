"""Unit tests for the automation-extraction pass in ``script/sync_components.py``.

The full integration test (downloading the live schema bundle) is
prohibitively slow and platform-flaky on CI (the cache lives under
``.cache/`` and Windows runners don't share it). Instead, these
tests feed the extractor a hand-crafted in-memory mock schema and
assert the structural decomposition matches what we expect for the
canonical cases: component-scoped action, core action with
``then:`` placeholder, condition with ``accepts_condition_list``,
component trigger with nested params, light effect.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

# The sync script lives under ``script/`` and isn't on the package
# path; add it to ``sys.path`` once at module import.
_SCRIPT_DIR = Path(__file__).parent.parent / "script"
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import sync_components  # noqa: E402 — sys.path manipulation must precede the import


def _write_schema(tmp_path: Path, filename: str, payload: dict) -> Path:
    """Drop a schema file under tmp_path/schema/ and return the dir."""
    schema_dir = tmp_path / "schema"
    schema_dir.mkdir(exist_ok=True)
    (schema_dir / filename).write_text(json.dumps(payload))
    return schema_dir


def test_build_automations_extracts_component_action(tmp_path: Path) -> None:
    """A component-scoped action emits one entry with the expected shape."""
    schema_dir = _write_schema(
        tmp_path,
        "switch.json",
        {
            "switch": {
                "action": {
                    "toggle": {
                        "maybe": "id",
                        "schema": {
                            "config_vars": {
                                "id": {
                                    "key": "Required",
                                    "type": "use_id",
                                    "use_id_type": "switch_::Switch",
                                },
                            },
                        },
                        "type": "schema",
                        "docs": "Toggle the switch.",
                    },
                },
                "schemas": {},
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    actions = {a["id"]: a for a in result["actions"]}
    assert "switch.toggle" in actions
    toggle = actions["switch.toggle"]
    assert toggle["domain"] == "switch"
    assert toggle["name"] == "Switch → Toggle"
    assert toggle["is_control_flow"] is False
    assert toggle["accepts_action_list"] == []
    # The ``maybe`` shorthand key surfaces as ``scalar_shorthand_key``.
    assert toggle["scalar_shorthand_key"] == "id"


def test_build_automations_captures_value_and_absent_shorthand_keys(tmp_path: Path) -> None:
    """``maybe`` becomes ``scalar_shorthand_key``; its absence yields ``None``."""
    schema_dir = _write_schema(
        tmp_path,
        "logger.json",
        {
            "logger": {
                "action": {
                    "log": {
                        "maybe": "format",
                        "schema": {
                            "config_vars": {"format": {"key": "Required", "type": "string"}}
                        },
                        "type": "schema",
                        "docs": "Log a message.",
                    },
                    "set_level": {
                        "schema": {"config_vars": {"level": {"key": "Required", "type": "enum"}}},
                        "type": "schema",
                        "docs": "Set the log level.",
                    },
                },
                "schemas": {},
            },
        },
    )
    actions = {
        a["id"]: a
        for a in sync_components.build_automations(
            restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
        )["actions"]
    }
    assert actions["logger.log"]["scalar_shorthand_key"] == "format"
    assert actions["logger.set_level"]["scalar_shorthand_key"] is None


def test_build_automations_inherits_shorthand_key_through_extends(tmp_path: Path) -> None:
    """An extended base's ``maybe`` becomes ``scalar_shorthand_key``; a bare id stays ``None``."""
    schema_dir = _write_schema(
        tmp_path,
        "switch.json",
        {
            "switch": {
                "action": {
                    "toggle": {
                        "schema": {"extends": ["switch.SWITCH_ACTION_SCHEMA"]},
                        "type": "schema",
                        "docs": "Toggle the switch.",
                    },
                },
                "schemas": {
                    "SWITCH_ACTION_SCHEMA": {
                        "maybe": "id",
                        "schema": {
                            "config_vars": {
                                "id": {"key": "Required", "type": "use_id"},
                            },
                        },
                        "type": "schema",
                    },
                },
            },
        },
    )
    _write_schema(
        tmp_path,
        "time.json",
        {
            "time": {
                "condition": {
                    "has_time": {
                        "schema": {
                            "config_vars": {"id": {"key": "GeneratedID", "type": "use_id"}},
                        },
                        "type": "schema",
                        "docs": "Check time is valid.",
                    },
                },
                "schemas": {},
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    actions = {a["id"]: a for a in result["actions"]}
    conditions = {c["id"]: c for c in result["conditions"]}
    assert actions["switch.toggle"]["scalar_shorthand_key"] == "id"
    assert conditions["time.has_time"]["scalar_shorthand_key"] is None


def test_build_automations_strips_then_from_control_flow_action_params(
    tmp_path: Path,
) -> None:
    """``then:`` / ``else:`` placeholders surface on ``accepts_action_list``."""
    schema_dir = _write_schema(
        tmp_path,
        "esphome.json",
        {
            "core": {
                "action": {
                    "if": {
                        "schema": {
                            "config_vars": {
                                "condition": {
                                    "key": "Required",
                                    "registry": "condition",
                                    "type": "registry",
                                },
                                "then": {
                                    "is_list": True,
                                    "key": "Optional",
                                    "registry": "action",
                                    "type": "registry",
                                },
                                "else": {
                                    "is_list": True,
                                    "key": "Optional",
                                    "registry": "action",
                                    "type": "registry",
                                },
                            },
                        },
                        "type": "schema",
                        "docs": "Conditional execution.",
                    },
                },
                "condition": {},
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    if_action = next(a for a in result["actions"] if a["id"] == "if")
    assert if_action["is_control_flow"] is True
    assert if_action["has_else_branch"] is True
    assert if_action["has_condition_gate"] is True
    # Stable ordering: ``then`` before ``else``.
    assert if_action["accepts_action_list"] == ["then", "else"]
    # The placeholder keys are stripped from ``config_entries``.
    cfg_keys = {e["key"] for e in if_action["config_entries"]}
    assert "then" not in cfg_keys
    assert "else" not in cfg_keys
    assert "condition" not in cfg_keys


def _core_action_schema(tmp_path: Path, name: str, config_vars: dict) -> Path:
    return _write_schema(
        tmp_path,
        "esphome.json",
        {
            "core": {
                "action": {
                    name: {
                        "schema": {"config_vars": config_vars},
                        "type": "schema",
                        "docs": f"{name} docs.",
                    },
                },
                "condition": {},
            },
        },
    )


_CONDITION_VAR = {"key": "Required", "registry": "condition", "type": "registry"}
_THEN_VAR = {"is_list": True, "key": "Optional", "registry": "action", "type": "registry"}


def test_build_automations_emits_condition_gate_without_action_list(tmp_path: Path) -> None:
    """A gate-only action (``wait_until``) carries ``has_condition_gate`` and no action list."""
    schema_dir = _core_action_schema(
        tmp_path,
        "wait_until",
        {"condition": _CONDITION_VAR, "timeout": {"key": "Optional", "type": "time_period"}},
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    action = next(a for a in result["actions"] if a["id"] == "wait_until")
    assert action["has_condition_gate"] is True
    assert action["is_control_flow"] is True
    assert action["accepts_action_list"] == []
    assert {e["key"] for e in action["config_entries"]} == {"timeout"}


def test_build_automations_emits_condition_gate_beside_action_list(tmp_path: Path) -> None:
    """``while`` carries both the gate and its ``then`` list."""
    schema_dir = _core_action_schema(
        tmp_path, "while", {"condition": _CONDITION_VAR, "then": _THEN_VAR}
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    action = next(a for a in result["actions"] if a["id"] == "while")
    assert action["has_condition_gate"] is True
    assert action["accepts_action_list"] == ["then"]
    assert action["has_else_branch"] is False
    assert action["config_entries"] == []


def test_build_automations_action_list_alone_is_not_a_gate(tmp_path: Path) -> None:
    """``repeat`` is control flow without a condition gate."""
    schema_dir = _core_action_schema(
        tmp_path, "repeat", {"count": {"key": "Required", "type": "integer"}, "then": _THEN_VAR}
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    action = next(a for a in result["actions"] if a["id"] == "repeat")
    assert action["has_condition_gate"] is False
    assert action["is_control_flow"] is True


def test_build_automations_promotes_inline_trigger_keys_to_action_list(
    tmp_path: Path,
) -> None:
    """Inline ``on_*`` triggers on an action surface on ``accepts_action_list``."""
    schema_dir = _write_schema(
        tmp_path,
        "wifi.json",
        {
            "wifi": {
                "action": {
                    "configure": {
                        "schema": {
                            "config_vars": {
                                "ssid": {"key": "Required", "type": "string"},
                                "on_connect": {
                                    "key": "Optional",
                                    "type": "trigger",
                                    "docs": "Run on connect.",
                                },
                                "on_error": {
                                    "key": "Optional",
                                    "type": "trigger",
                                    "docs": "Run on error.",
                                },
                            },
                        },
                        "type": "schema",
                        "docs": "Reconfigure WiFi.",
                    },
                },
                "schemas": {},
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    action = next(a for a in result["actions"] if a["id"] == "wifi.configure")
    assert action["accepts_action_list"] == ["on_connect", "on_error"]
    # A triggered action is not control flow; it keeps its normal form fields.
    assert action["is_control_flow"] is False
    assert action["has_else_branch"] is False
    assert action["has_condition_gate"] is False
    cfg_keys = {e["key"] for e in action["config_entries"]}
    assert "ssid" in cfg_keys
    assert "on_connect" not in cfg_keys
    assert "on_error" not in cfg_keys


def test_build_automations_promotes_extends_inherited_trigger_keys(
    tmp_path: Path,
) -> None:
    """``on_*`` triggers inherited through ``extends`` reach ``accepts_action_list``."""
    schema_dir = _write_schema(
        tmp_path,
        "http_request.json",
        {
            "http_request": {
                "action": {
                    "get": {
                        "schema": {
                            "config_vars": {"method": {"key": "Optional", "type": "string"}},
                            "extends": ["http_request.HTTP_REQUEST_ACTION_SCHEMA"],
                        },
                        "type": "schema",
                        "docs": "Send a GET request.",
                    },
                },
                "schemas": {
                    "HTTP_REQUEST_ACTION_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "url": {"key": "Required", "type": "string"},
                                "on_response": {
                                    "key": "Optional",
                                    "type": "trigger",
                                    "docs": "Run on response.",
                                },
                                "on_error": {
                                    "key": "Optional",
                                    "type": "trigger",
                                    "docs": "Run on error.",
                                },
                            },
                        },
                        "type": "schema",
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    action = next(a for a in result["actions"] if a["id"] == "http_request.get")
    assert action["accepts_action_list"] == ["on_error", "on_response"]
    assert action["is_control_flow"] is False
    cfg_keys = {e["key"] for e in action["config_entries"]}
    assert "url" in cfg_keys  # inherited form field survives
    assert "on_response" not in cfg_keys
    assert "on_error" not in cfg_keys


def test_build_automations_extracts_condition_combinator(tmp_path: Path) -> None:
    """A boolean combinator (``and``) declares ``accepts_condition_list=True``."""
    schema_dir = _write_schema(
        tmp_path,
        "esphome.json",
        {
            "core": {
                "action": {},
                "condition": {
                    "and": {
                        "is_list": True,
                        "registry": "condition",
                        "type": "registry",
                        "docs": "All sub-conditions must be true.",
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    and_cond = next(c for c in result["conditions"] if c["id"] == "and")
    assert and_cond["accepts_condition_list"] is True
    assert and_cond["domain"] == "core"


def test_build_automations_not_accepts_condition_list_without_is_list(tmp_path: Path) -> None:
    """``not`` is list-accepting even though its schema body lacks ``is_list``."""
    schema_dir = _write_schema(
        tmp_path,
        "esphome.json",
        {
            "core": {
                "action": {},
                "condition": {
                    "not": {
                        "registry": "condition",
                        "type": "registry",
                        "docs": "The sub-condition must be false.",
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    not_cond = next(c for c in result["conditions"] if c["id"] == "not")
    assert not_cond["accepts_condition_list"] is True


def test_build_automations_flips_platform_scoped_action_id(tmp_path: Path) -> None:
    """Platform-scoped action id flips to ESPHome's ``<domain>.<platform>`` wire form."""
    schema_dir = _write_schema(
        tmp_path,
        "template.json",
        {
            "template.sensor": {
                "action": {
                    "publish": {
                        "schema": {
                            "config_vars": {
                                "id": {"key": "Required", "type": "use_id"},
                                "state": {"key": "Required", "templatable": True},
                            },
                        },
                        "type": "schema",
                        "docs": "Publish a state to a template sensor.",
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids={"sensor.template"}
    )
    ids = {a["id"] for a in result["actions"]}
    assert "sensor.template.publish" in ids
    assert "template.sensor.publish" not in ids
    publish = next(a for a in result["actions"] if a["id"] == "sensor.template.publish")
    assert publish["domain"] == "sensor.template"


def test_build_automations_flips_platform_scoped_condition_id(tmp_path: Path) -> None:
    """Platform-scoped condition id flips to the same ``<domain>.<platform>`` wire form."""
    schema_dir = _write_schema(
        tmp_path,
        "duty_time.json",
        {
            "duty_time.sensor": {
                "condition": {
                    "is_running": {
                        "schema": {"config_vars": {"id": {"key": "Required", "type": "use_id"}}},
                        "type": "schema",
                        "docs": "Check whether the duty-time sensor is running.",
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids={"sensor.duty_time"}
    )
    ids = {c["id"] for c in result["conditions"]}
    assert "sensor.duty_time.is_running" in ids
    assert "duty_time.sensor.is_running" not in ids


def test_build_automations_keeps_in_component_namespace_action_id_verbatim(
    tmp_path: Path,
) -> None:
    """A dotted prefix whose base isn't a platform domain stays verbatim (``espnow.peer``)."""
    schema_dir = _write_schema(
        tmp_path,
        "espnow.json",
        {
            "espnow.peer": {
                "action": {
                    "add": {
                        "schema": {"config_vars": {"peer": {"key": "Required"}}},
                        "type": "schema",
                        "docs": "Add an ESP-NOW peer.",
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    ids = {a["id"] for a in result["actions"]}
    assert "espnow.peer.add" in ids
    assert "peer.espnow.add" not in ids


def test_build_automations_extracts_component_trigger_with_nested_params(
    tmp_path: Path,
) -> None:
    """A trigger schema with config_vars emits trigger params on the catalog entry."""
    schema_dir = _write_schema(
        tmp_path,
        "binary_sensor.json",
        {
            "binary_sensor": {
                "action": {},
                "condition": {},
                "schemas": {
                    "_BINARY_SENSOR_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_click": {
                                    "key": "Optional",
                                    "schema": {
                                        "config_vars": {
                                            "min_length": {
                                                "key": "Optional",
                                                "default": "50ms",
                                                "schema": {
                                                    "extends": [
                                                        "core.positive_time_period_milliseconds",
                                                    ],
                                                },
                                                "type": "schema",
                                            },
                                            "then": {"type": "trigger"},
                                        },
                                    },
                                    "type": "trigger",
                                },
                            },
                        },
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    on_click = next(t for t in result["triggers"] if t["id"] == "binary_sensor.on_click")
    assert on_click["applies_to"] == ["binary_sensor"]
    assert on_click["is_device_level"] is False
    cfg_keys = {e["key"] for e in on_click["config_entries"]}
    assert "min_length" in cfg_keys
    assert "then" not in cfg_keys  # placeholder stripped


def test_build_automations_peels_an_extends_only_trigger_wrapper(tmp_path: Path) -> None:
    """A trigger key wrapping a shared trigger schema emits with the base's params and own docs."""
    trigger_ref = {"key": "Optional", "schema": {"extends": ["sun.ELEVATION_AUTOMATIONS_SCHEMA"]}}
    schema_dir = _write_schema(
        tmp_path,
        "sun.json",
        {
            "sun": {
                "schemas": {
                    "ELEVATION_AUTOMATIONS_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "elevation": {"key": "Optional", "default": "-0.83333"},
                                "then": {"type": "trigger"},
                            },
                        },
                        "type": "trigger",
                    },
                    "CONFIG_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_sunrise": {
                                    **trigger_ref,
                                    "type": "schema",
                                    "docs": "An automation to perform at sunrise.",
                                },
                                "on_sunset": {**trigger_ref, "type": "schema"},
                                "on_noon": {
                                    "key": "Optional",
                                    "schema": {"extends": ["sun.CONFIG_SCHEMA"]},
                                    "type": "schema",
                                },
                                "on_dusk": {
                                    "key": "Optional",
                                    "schema": {
                                        "extends": ["sun.ELEVATION_AUTOMATIONS_SCHEMA"],
                                        "config_vars": {"offset": {"key": "Optional"}},
                                    },
                                    "type": "schema",
                                },
                                "on_dawn": {
                                    "key": "Optional",
                                    "schema": {
                                        "extends": [
                                            "sun.ELEVATION_AUTOMATIONS_SCHEMA",
                                            "sun.CONFIG_SCHEMA",
                                        ],
                                    },
                                    "type": "schema",
                                },
                            },
                        },
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    triggers = {t["id"]: t for t in result["triggers"]}
    assert set(triggers) == {"sun.on_sunrise", "sun.on_sunset"}
    sunrise = triggers["sun.on_sunrise"]
    assert sunrise["description"] == "An automation to perform at sunrise."
    assert [e["key"] for e in sunrise["config_entries"]] == ["elevation"]


def test_build_automations_trigger_params_are_not_advanced(tmp_path: Path) -> None:
    """A trigger's per-entry params surface on the main form, not behind 'advanced'."""
    schema_dir = _write_schema(
        tmp_path,
        "time.json",
        {
            "time": {
                "schemas": {
                    "TIME_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_time": {
                                    "key": "Optional",
                                    "type": "trigger",
                                    "schema": {
                                        "config_vars": {
                                            # Optional + not an "important" key: the name-based
                                            # heuristic would default it to advanced.
                                            "seconds": {"key": "Optional"},
                                            "then": {"type": "trigger"},
                                        }
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    on_time = next(t for t in result["triggers"] if t["id"] == "time.on_time")
    seconds = next(e for e in on_time["config_entries"] if e["key"] == "seconds")
    assert not seconds.get("advanced")


def test_build_automations_promotes_multi_click_timing_to_multi_value(tmp_path: Path) -> None:
    """Live detection marks the bare-list ``timing`` param ``multi_value``, not a scalar sibling."""
    # The synthetic bundle supplies the param *entries* (the dumper leaves
    # both untyped); the ``multi_value`` signal comes from introspecting
    # the live ``binary_sensor`` module, keyed on the real trigger/param
    # names — so the same shape under a different name would not be promoted.
    schema_dir = _write_schema(
        tmp_path,
        "binary_sensor.json",
        {
            "binary_sensor": {
                "schemas": {
                    "BINARY_SENSOR_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_multi_click": {
                                    "key": "Optional",
                                    "type": "trigger",
                                    "schema": {
                                        "config_vars": {
                                            "timing": {"key": "Required"},
                                            "invalid_cooldown": {"key": "Optional"},
                                            "then": {"type": "trigger"},
                                        }
                                    },
                                },
                            },
                        },
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    trigger = next(t for t in result["triggers"] if t["id"] == "binary_sensor.on_multi_click")
    entries = {e["key"]: e for e in trigger["config_entries"]}
    assert entries["timing"]["multi_value"] is True
    # ``invalid_cooldown`` is a scalar, not a bare list — detection is selective.
    assert entries["invalid_cooldown"].get("multi_value") is not True


def test_build_automations_skips_non_dict_schema_bodies_and_non_trigger_vars(
    tmp_path: Path,
) -> None:
    """Malformed schema bodies and non-trigger config_vars are skipped, not emitted."""
    schema_dir = _write_schema(
        tmp_path,
        "x.json",
        {
            "x": {
                "schemas": {
                    "BAD": "not a dict",
                    "OK": {"schema": {"config_vars": {"foo": {"key": "Optional"}}}},
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    assert all(t["id"] != "x.foo" for t in result["triggers"])


def test_build_automations_supports_list_from_live_single(tmp_path: Path) -> None:
    """supports_list comes from ESPHome's live single flag, not the schema params."""
    _params = {"config_vars": {"seconds": {"key": "Optional"}, "then": {"type": "trigger"}}}
    _write_schema(
        tmp_path,
        "esphome.json",
        {
            "esphome": {
                "schemas": {
                    "ESPHOME_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_boot": {
                                    "key": "Optional",
                                    "schema": _params,
                                    "type": "trigger",
                                },
                            },
                        },
                    },
                },
            },
        },
    )
    # A component trigger absent from real esphome: introspection can't read its
    # single flag, so it stays the conservative supports_list=False despite params.
    schema_dir = _write_schema(
        tmp_path,
        "demo.json",
        {
            "demo": {
                "schemas": {
                    "DEMO_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_made_up_zzz": {
                                    "key": "Optional",
                                    "schema": _params,
                                    "type": "trigger",
                                },
                            },
                        },
                    },
                },
            },
        },
    )
    triggers = {
        t["id"]: t
        for t in sync_components.build_automations(
            restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
        )["triggers"]
    }
    # Device-level on_boot is single=False in core config -> list-capable.
    assert triggers["on_boot"]["is_device_level"] is True
    assert triggers["on_boot"]["supports_list"] is True
    # Unknown component trigger with params -> conservative False (no heuristic).
    assert triggers["demo.on_made_up_zzz"]["supports_list"] is False


def test_build_automations_extracts_light_effect(tmp_path: Path) -> None:
    """A light effect entry surfaces under ``light_effects`` with its params."""
    schema_dir = _write_schema(
        tmp_path,
        "light.json",
        {
            "light": {
                "action": {},
                "condition": {},
                "effects": {
                    "flicker": {
                        "schema": {
                            "config_vars": {
                                "alpha": {"default": "0.95", "key": "Optional"},
                                "intensity": {"default": "0.015", "key": "Optional"},
                            },
                        },
                        "type": "schema",
                        "docs": "Candle flicker effect.",
                    },
                },
                "schemas": {},
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    flicker = next(e for e in result["light_effects"] if e["id"] == "flicker")
    assert flicker["name"] == "Light → Flicker"
    cfg_keys = {e["key"] for e in flicker["config_entries"]}
    assert "alpha" in cfg_keys
    assert "intensity" in cfg_keys


def test_build_automations_dedupes_by_id(tmp_path: Path) -> None:
    """Duplicate registry entries across files are deduplicated by id."""
    # Two schema files both register ``switch.toggle`` — should
    # produce a single output entry.
    schema_dir = _write_schema(
        tmp_path,
        "switch.json",
        {
            "switch": {
                "action": {
                    "toggle": {"type": "schema", "docs": "first"},
                },
                "schemas": {},
            },
        },
    )
    (schema_dir / "switch_dup.json").write_text(
        json.dumps(
            {
                "switch": {
                    "action": {
                        "toggle": {"type": "schema", "docs": "dup"},
                    },
                    "schemas": {},
                },
            },
        ),
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    matching = [a for a in result["actions"] if a["id"] == "switch.toggle"]
    assert len(matching) == 1


def test_core_lambda_action_synthesizes_lambda_field() -> None:
    """The core ``lambda`` action gets a single LAMBDA field + shorthand key.

    The schema bundle carries no ``schema`` for the bare lambda block, so the
    extractor would otherwise leave ``config_entries`` empty and the visual
    editor would render no editor (#1119).
    """
    action = sync_components._convert_automation_action(
        top_key="core",
        domain="core",
        wire_prefix="core",
        name="lambda",
        body={"docs": "Run C++."},
        schema_dir=Path("/unused"),
    )
    assert action is not None
    assert action["scalar_shorthand_key"] == "lambda"
    assert action["config_entries"] == [
        {
            "key": "lambda",
            "type": "lambda",
            "label": "Lambda",
            "description": "Run C++.",
            "required": True,
            "help_link": sync_components._CORE_LAMBDA_DOCS,
        }
    ]


def test_core_lambda_condition_synthesizes_lambda_field() -> None:
    """The core ``lambda`` condition gets the same synthesized LAMBDA field."""
    condition = sync_components._convert_automation_condition(
        top_key="core",
        domain="core",
        wire_prefix="core",
        name="lambda",
        body={"docs": "Return a bool."},
        schema_dir=Path("/unused"),
    )
    assert condition is not None
    assert condition["scalar_shorthand_key"] == "lambda"
    assert [e["type"] for e in condition["config_entries"]] == ["lambda"]
    assert condition["config_entries"][0]["key"] == "lambda"
    assert condition["config_entries"][0]["required"] is True


def test_build_automations_extracts_extends_inherited_hub_triggers(tmp_path: Path) -> None:
    """A hub CONFIG_SCHEMA's extends-inherited ``on_*`` keys emit hub-qualified triggers."""
    schema_dir = _write_schema(
        tmp_path,
        "fakehub.json",
        {
            "fakehub": {
                "schemas": {
                    "FAKEHUB_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_tag": {
                                    "key": "Optional",
                                    "type": "trigger",
                                    "docs": "Fires when a tag is read.",
                                },
                            },
                        },
                    },
                },
            },
        },
    )
    _write_schema(
        tmp_path,
        "fakehub_i2c.json",
        {
            "fakehub_i2c": {
                "schemas": {
                    "CONFIG_SCHEMA": {
                        "schema": {
                            "extends": ["fakehub.FAKEHUB_SCHEMA"],
                            "config_vars": {"address": {"key": "Optional"}},
                        },
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    triggers = {t["id"]: t for t in result["triggers"]}
    assert "fakehub.on_tag" in triggers
    inherited = triggers["fakehub_i2c.on_tag"]
    assert inherited["applies_to"] == ["fakehub_i2c"]
    assert inherited["is_device_level"] is False


def test_build_automations_does_not_merge_extends_outside_hub_config_schema(
    tmp_path: Path,
) -> None:
    """Platform schemas and non-CONFIG_SCHEMA hub schemas keep the own-vars scan."""
    schema_dir = _write_schema(
        tmp_path,
        "switch.json",
        {
            "switch": {
                "schemas": {
                    "SWITCH_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_turn_on": {"key": "Optional", "type": "trigger"},
                            },
                        },
                    },
                },
            },
        },
    )
    _write_schema(
        tmp_path,
        "template.switch.json",
        {
            "template.switch": {
                "schemas": {
                    "CONFIG_SCHEMA": {
                        "schema": {"extends": ["switch.SWITCH_SCHEMA"]},
                    },
                },
            },
        },
    )
    _write_schema(
        tmp_path,
        "fakeled.json",
        {
            "fakeled": {
                "schemas": {
                    "BASE_SCHEMA": {
                        "schema": {"extends": ["switch.SWITCH_SCHEMA"]},
                    },
                },
            },
        },
    )
    ids = {
        t["id"]
        for t in sync_components.build_automations(
            restrictive_references=set(), schema_dir=schema_dir, component_ids={"switch.template"}
        )["triggers"]
    }
    assert "switch.on_turn_on" in ids
    assert "template.switch.on_turn_on" not in ids
    assert "fakeled.on_turn_on" not in ids


def test_build_automations_skips_action_schema_response_handlers(tmp_path: Path) -> None:
    """``*_ACTION_SCHEMA`` on_success/on_error are action-nested, not component triggers."""
    schema_dir = _write_schema(
        tmp_path,
        "api.json",
        {
            "api": {
                "schemas": {
                    "CONFIG_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_client_connected": {"key": "Optional", "type": "trigger"},
                            },
                        },
                    },
                    "HOMEASSISTANT_ACTION_ACTION_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_success": {"key": "Optional", "type": "trigger"},
                                "on_error": {"key": "Optional", "type": "trigger"},
                            },
                        },
                    },
                },
            },
        },
    )
    ids = {
        t["id"]
        for t in sync_components.build_automations(
            restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
        )["triggers"]
    }
    # The component's own CONFIG_SCHEMA trigger survives.
    assert "api.on_client_connected" in ids
    # The action's nested response handlers must not leak as component triggers.
    assert "api.on_success" not in ids
    assert "api.on_error" not in ids


def test_build_automations_merged_hub_trigger_dedupes_against_base(tmp_path: Path) -> None:
    """A CONFIG_SCHEMA extending a same-file base yields one entry per trigger id."""
    schema_dir = _write_schema(
        tmp_path,
        "fakehub.json",
        {
            "fakehub": {
                "schemas": {
                    "FAKEHUB_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "on_tag": {"key": "Optional", "type": "trigger"},
                            },
                        },
                    },
                    "CONFIG_SCHEMA": {
                        "schema": {"extends": ["fakehub.FAKEHUB_SCHEMA"]},
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    matching = [t for t in result["triggers"] if t["id"] == "fakehub.on_tag"]
    assert len(matching) == 1


def _trigger_section(key: str, docs: str = "", schema: dict | None = None) -> dict:
    var: dict = {"key": "Optional", "type": "trigger", "docs": docs}
    if schema is not None:
        var["schema"] = schema
    return {"schemas": {"CONFIG_SCHEMA": {"schema": {"config_vars": {key: var}}}}}


def test_build_automations_drops_platform_twins_of_domain_level_triggers(
    tmp_path: Path, monkeypatch
) -> None:
    """A driver's restated ``on_touch`` yields only the documented ``touchscreen.on_touch``."""
    monkeypatch.setattr(sync_components, "_live_trigger_singles", lambda top_key: frozenset())
    schema_dir = _write_schema(
        tmp_path, "touchscreen.json", {"touchscreen": _trigger_section("on_touch", "Fires.")}
    )
    _write_schema(tmp_path, "xpt2046.json", {"xpt2046.touchscreen": _trigger_section("on_touch")})
    _write_schema(
        tmp_path, "rotary_encoder.json", {"rotary_encoder.sensor": _trigger_section("on_clockwise")}
    )
    result = sync_components.build_automations(
        restrictive_references=set(),
        schema_dir=schema_dir,
        component_ids={"touchscreen.xpt2046", "sensor.rotary_encoder"},
    )
    ids = {t["id"] for t in result["triggers"]}
    assert "touchscreen.on_touch" in ids
    assert "xpt2046.touchscreen.on_touch" not in ids
    assert "rotary_encoder.sensor.on_clockwise" in ids


def test_build_automations_links_undocumented_triggers_to_their_component(
    tmp_path: Path, monkeypatch
) -> None:
    """An undocumented trigger links its component's docs page; a documented one keeps its own."""
    monkeypatch.setattr(sync_components, "_live_trigger_singles", lambda top_key: frozenset())
    schema_dir = _write_schema(tmp_path, "lvgl.json", {"lvgl": _trigger_section("on_idle")})
    _write_schema(
        tmp_path,
        "remote_receiver.json",
        {
            "remote_receiver": _trigger_section(
                "on_nec",
                "Fires. *See also: [Remote](https://esphome.io/components/remote_receiver/#automations)*",
            )
        },
    )
    _write_schema(tmp_path, "beken_irda.json", {"beken_irda": _trigger_section("on_nec")})
    result = sync_components.build_automations(
        restrictive_references=set(),
        schema_dir=schema_dir,
        component_ids=set(),
        component_docs={
            "lvgl": "https://esphome.io/components/lvgl/",
            "remote_receiver": "https://esphome.io/components/remote_receiver/",
        },
    )
    urls = {t["id"]: t["docs_url"] for t in result["triggers"]}
    assert urls["lvgl.on_idle"] == "https://esphome.io/components/lvgl/"
    assert urls["remote_receiver.on_nec"] == (
        "https://esphome.io/components/remote_receiver/#automations"
    )
    assert urls["beken_irda.on_nec"] == sync_components._CORE_AUTOMATION_DOCS


def test_build_automations_keeps_platform_trigger_with_its_own_params(
    tmp_path: Path, monkeypatch
) -> None:
    """A platform-scoped trigger carrying params is a specialisation, not a twin."""
    monkeypatch.setattr(sync_components, "_live_trigger_singles", lambda top_key: frozenset())
    schema_dir = _write_schema(
        tmp_path, "touchscreen.json", {"touchscreen": _trigger_section("on_touch", "Fires.")}
    )
    _write_schema(
        tmp_path,
        "xpt2046.json",
        {
            "xpt2046.touchscreen": _trigger_section(
                "on_touch",
                schema={"config_vars": {"threshold": {"key": "Optional", "type": "integer"}}},
            )
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids={"touchscreen.xpt2046"}
    )
    ids = {t["id"] for t in result["triggers"]}
    assert {"touchscreen.on_touch", "xpt2046.touchscreen.on_touch"} <= ids


def test_build_automations_keeps_platform_trigger_with_its_own_docs(
    tmp_path: Path, monkeypatch
) -> None:
    """A documented platform-scoped trigger is a specialisation, not a twin."""
    monkeypatch.setattr(sync_components, "_live_trigger_singles", lambda top_key: frozenset())
    schema_dir = _write_schema(
        tmp_path, "touchscreen.json", {"touchscreen": _trigger_section("on_touch", "Fires.")}
    )
    _write_schema(
        tmp_path,
        "xpt2046.json",
        {"xpt2046.touchscreen": _trigger_section("on_touch", "Fires on this driver.")},
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids={"touchscreen.xpt2046"}
    )
    assert "xpt2046.touchscreen.on_touch" in {t["id"] for t in result["triggers"]}


def test_build_automations_keeps_platform_trigger_with_its_own_list_shape(
    tmp_path: Path, monkeypatch
) -> None:
    """A platform-scoped trigger whose list shape differs from the domain's is kept."""
    monkeypatch.setattr(
        sync_components,
        "_live_trigger_singles",
        lambda top_key: frozenset(
            {("on_touch", False)} if top_key == "xpt2046.touchscreen" else ()
        ),
    )
    schema_dir = _write_schema(
        tmp_path, "touchscreen.json", {"touchscreen": _trigger_section("on_touch", "Fires.")}
    )
    _write_schema(tmp_path, "xpt2046.json", {"xpt2046.touchscreen": _trigger_section("on_touch")})
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids={"touchscreen.xpt2046"}
    )
    kept = {t["id"]: t for t in result["triggers"]}
    assert kept["xpt2046.touchscreen.on_touch"]["supports_list"] is True
    assert kept["touchscreen.on_touch"]["supports_list"] is False


def test_build_automations_fails_on_two_domain_triggers_for_one_key(tmp_path: Path) -> None:
    """Two domain-level ids hosting one key on one domain fail the sync loudly."""
    schema_dir = _write_schema(
        tmp_path, "display.json", {"display": _trigger_section("on_page", "Fires.")}
    )
    _write_schema(tmp_path, "page.json", {"page.display": _trigger_section("on_page")})
    with pytest.raises(RuntimeError, match="on_page"):
        sync_components.build_automations(
            restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
        )


def _in_range_schema_dir(tmp_path: Path) -> Path:
    return _write_schema(
        tmp_path,
        "sensor.json",
        {
            "sensor": {
                "condition": {
                    "in_range": {
                        "schema": {
                            "config_vars": {
                                "id": {
                                    "key": "Required",
                                    "type": "use_id",
                                    "use_id_type": "sensor::Sensor",
                                },
                                "above": {"key": "Optional", "docs": "**float**: The minimum."},
                                "below": {"key": "Optional", "docs": "**float**: The maximum."},
                            },
                        },
                        "type": "schema",
                        "docs": "Passes while inside a range.",
                    },
                },
            },
        },
    )


def test_build_automations_stamps_registry_required_groups(tmp_path: Path) -> None:
    """Grouped fields lose ``advanced`` and the body gains ``required_groups`` (#1905)."""
    result = sync_components.build_automations(
        restrictive_references=set(),
        schema_dir=_in_range_schema_dir(tmp_path),
        component_ids=set(),
        registry_groups={
            "condition": {
                "sensor.in_range": [{"kind": "at_least_one", "keys": ["above", "below"]}],
            },
        },
    )
    cond = next(c for c in result["conditions"] if c["id"] == "sensor.in_range")
    assert cond["required_groups"] == [{"kind": "at_least_one", "keys": ["above", "below"]}]
    by_key = {e["key"]: e for e in cond["config_entries"]}
    assert not by_key["above"].get("advanced")
    assert not by_key["below"].get("advanced")
    assert by_key["above"]["description"].startswith(
        "**Required — set at least one of:** `above`, `below`."
    )


def test_build_automations_clears_required_on_group_members(tmp_path: Path) -> None:
    """A bundle-Required member of an exactly-one group loses per-field required."""
    schema_dir = _write_schema(
        tmp_path,
        "homeassistant.json",
        {
            "homeassistant": {
                "action": {
                    "service": {
                        "schema": {
                            "config_vars": {
                                "action": {"key": "Required", "type": "string"},
                                "service": {"key": "Optional", "type": "string"},
                            },
                        },
                        "type": "schema",
                        "docs": "Call a Home Assistant action.",
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(),
        schema_dir=schema_dir,
        component_ids=set(),
        registry_groups={
            "action": {
                "homeassistant.service": [{"kind": "exactly_one", "keys": ["service", "action"]}],
            },
        },
    )
    action = next(a for a in result["actions"] if a["id"] == "homeassistant.service")
    by_key = {e["key"]: e for e in action["config_entries"]}
    assert not by_key["action"].get("required")
    assert not by_key["service"].get("required")


def test_build_automations_without_registry_groups_keeps_optional_fields_advanced(
    tmp_path: Path,
) -> None:
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=_in_range_schema_dir(tmp_path), component_ids=set()
    )
    cond = next(c for c in result["conditions"] if c["id"] == "sensor.in_range")
    assert "required_groups" not in cond
    by_key = {e["key"]: e for e in cond["config_entries"]}
    assert by_key["above"]["advanced"] is True
    assert by_key["below"]["advanced"] is True


def test_build_automations_drops_groups_over_non_form_keys(tmp_path: Path) -> None:
    """A group naming stripped control-flow keys (``if``'s then/else) emits nothing."""
    schema_dir = _write_schema(
        tmp_path,
        "esphome.json",
        {
            "core": {
                "action": {
                    "if": {
                        "schema": {
                            "config_vars": {
                                "condition": {
                                    "key": "Required",
                                    "registry": "condition",
                                    "type": "registry",
                                },
                                "then": {
                                    "is_list": True,
                                    "key": "Optional",
                                    "registry": "action",
                                    "type": "registry",
                                },
                                "else": {
                                    "is_list": True,
                                    "key": "Optional",
                                    "registry": "action",
                                    "type": "registry",
                                },
                            },
                        },
                        "type": "schema",
                        "docs": "Conditional execution.",
                    },
                },
                "condition": {},
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(),
        schema_dir=schema_dir,
        component_ids=set(),
        registry_groups={
            "action": {"if": [{"kind": "at_least_one", "keys": ["then", "else"]}]},
        },
    )
    if_action = next(a for a in result["actions"] if a["id"] == "if")
    assert "required_groups" not in if_action


def test_build_automations_applies_registry_refined_types(tmp_path: Path) -> None:
    """A live-registry refinement promotes an action field's type and units."""
    schema_dir = _write_schema(
        tmp_path,
        "http_request.json",
        {
            "http_request": {
                "action": {
                    "send": {
                        "schema": {
                            "config_vars": {
                                "max_response_buffer_size": {
                                    "key": "Optional",
                                    "docs": "**int**: Response buffer size.",
                                },
                            },
                        },
                        "type": "schema",
                        "docs": "Send a request.",
                    },
                },
                "schemas": {},
            },
        },
    )
    refined = {
        "action": {
            "http_request.send": {
                ("max_response_buffer_size",): sync_components.RefinedType(
                    "float_with_unit", unit_options=["B", "kB", "MB", "GB"]
                ),
            },
        },
    }
    result = sync_components.build_automations(
        restrictive_references=set(),
        schema_dir=schema_dir,
        component_ids=set(),
        registry_refined=refined,
    )
    action = {a["id"]: a for a in result["actions"]}["http_request.send"]
    entry = {e["key"]: e for e in action["config_entries"]}["max_response_buffer_size"]
    assert entry["type"] == "float_with_unit"
    assert entry["unit_options"] == ["B", "kB", "MB", "GB"]


def test_build_automations_applies_registry_ranges(tmp_path: Path) -> None:
    """A live-registry range lands on a numeric action field, not a string one."""
    schema_dir = _write_schema(
        tmp_path,
        "servo.json",
        {
            "servo": {
                "action": {
                    "write": {
                        "schema": {
                            "config_vars": {
                                "level": {"key": "Required", "docs": "**int**: Target level."},
                                "id": {"key": "Required", "type": "use_id"},
                            },
                        },
                        "type": "schema",
                        "docs": "Write a level.",
                    },
                },
                "schemas": {},
            },
        },
    )
    ranges = {"action": {"servo.write": {("level",): (-1, 1), ("id",): (0, 9)}}}
    result = sync_components.build_automations(
        restrictive_references=set(),
        schema_dir=schema_dir,
        component_ids=set(),
        registry_ranges=ranges,
    )
    action = {a["id"]: a for a in result["actions"]}["servo.write"]
    entries = {e["key"]: e for e in action["config_entries"]}
    assert entries["level"]["range"] == [-1, 1]
    assert entries["id"].get("range") is None


def test_registry_range_lands_only_after_refinement(tmp_path: Path) -> None:
    """A range on a string field bounds it only once refinement retypes it numeric."""
    schema_dir = _write_schema(
        tmp_path,
        "fan.json",
        {
            "fan": {
                "action": {
                    "set_speed": {
                        "schema": {"config_vars": {"speed": {"key": "Required"}}},
                        "type": "schema",
                        "docs": "Set the speed.",
                    },
                },
                "schemas": {},
            },
        },
    )
    refined = {
        "action": {"fan.set_speed": {("speed",): sync_components.RefinedType("float")}},
    }
    ranges = {"action": {"fan.set_speed": {("speed",): (0.0, 1.0)}}}
    result = sync_components.build_automations(
        restrictive_references=set(),
        schema_dir=schema_dir,
        component_ids=set(),
        registry_refined=refined,
        registry_ranges=ranges,
    )
    action = {a["id"]: a for a in result["actions"]}["fan.set_speed"]
    entry = {e["key"]: e for e in action["config_entries"]}["speed"]
    assert entry["type"] == "float"
    assert entry["range"] == [0.0, 1.0]


# ---------------------------------------------------------------------------
# esphome 2026.11: gate keys, branch-list actions, ``script.on_stop``
# ---------------------------------------------------------------------------


def test_build_automations_records_the_gate_keys_an_action_takes(tmp_path: Path) -> None:
    """``if`` takes ``condition`` / ``all`` / ``any``; ``while`` only ``condition``."""
    schema_dir = _write_schema(
        tmp_path,
        "esphome.json",
        {
            "core": {
                "action": {
                    "if": {
                        "schema": {
                            "config_vars": {
                                "all": _CONDITION_VAR,
                                "any": {"docs": "Any of these conditions."},
                                "condition": _CONDITION_VAR,
                                "then": _THEN_VAR,
                                "else": _THEN_VAR,
                            },
                        },
                        "type": "schema",
                        "docs": "if docs.",
                    },
                    "while": {
                        "schema": {"config_vars": {"condition": _CONDITION_VAR, "then": _THEN_VAR}},
                        "type": "schema",
                        "docs": "while docs.",
                    },
                },
                "condition": {},
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    actions = {a["id"]: a for a in result["actions"]}
    assert actions["if"]["condition_gate_keys"] == ["condition", "all", "any"]
    assert actions["if"]["has_condition_gate"] is True
    assert actions["while"]["condition_gate_keys"] == ["condition"]
    assert {e["key"] for e in actions["if"]["config_entries"]} == set()


def test_build_automations_derives_a_branch_list_action(tmp_path: Path) -> None:
    """A list of ``{if, then}`` choices is ``has_branches`` and binds only its ``else`` list."""
    schema_dir = _write_schema(
        tmp_path,
        "esphome.json",
        {
            "core": {
                "action": {
                    "choose": {
                        "is_list": True,
                        "schema": {
                            "config_vars": {
                                "choice_id": {
                                    "key": "GeneratedID",
                                    "id_type": {"class": "IfAction"},
                                },
                                "if": {
                                    "key": "Optional",
                                    "registry": "condition",
                                    "type": "registry",
                                },
                                "then": {"key": "Optional", **_THEN_VAR},
                                "else": {"key": "Optional", **_THEN_VAR},
                            },
                        },
                        "type": "schema",
                        "docs": "Run the first choice whose condition is true.",
                    },
                },
                "condition": {},
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    choose = next(a for a in result["actions"] if a["id"] == "choose")
    assert choose["has_branches"] is True
    assert choose["is_control_flow"] is True
    assert choose["has_else_branch"] is True
    assert choose["has_condition_gate"] is False
    assert choose["condition_gate_keys"] == []
    assert choose["accepts_action_list"] == ["else"]
    assert choose["config_entries"] == []


def test_build_automations_list_body_without_a_choice_shape_has_no_branches(
    tmp_path: Path,
) -> None:
    """``is_list`` alone is not a branch list; the item must pair a condition with actions."""
    schema_dir = _write_schema(
        tmp_path,
        "esphome.json",
        {
            "core": {
                "action": {
                    "many": {
                        "is_list": True,
                        "schema": {"config_vars": {"then": _THEN_VAR}},
                        "type": "schema",
                        "docs": "many docs.",
                    },
                },
                "condition": {},
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
    )
    many = next(a for a in result["actions"] if a["id"] == "many")
    assert many["has_branches"] is False
    assert many["accepts_action_list"] == ["then"]


def test_build_automations_fails_on_an_undetected_choice_shape(tmp_path: Path) -> None:
    """A list action pairing ``if`` with ``then`` that is not a branch list stops the sync."""
    schema_dir = _write_schema(
        tmp_path,
        "esphome.json",
        {
            "core": {
                "action": {
                    "odd": {
                        "is_list": True,
                        "schema": {
                            "config_vars": {
                                "if": {"docs": "A condition."},
                                "then": _THEN_VAR,
                            },
                        },
                        "type": "schema",
                        "docs": "odd docs.",
                    },
                },
                "condition": {},
            },
        },
    )
    with pytest.raises(RuntimeError, match="not a branch list"):
        sync_components.build_automations(
            restrictive_references=set(), schema_dir=schema_dir, component_ids=set()
        )


def test_build_automations_extracts_script_on_stop_trigger(tmp_path: Path) -> None:
    """``script.on_stop`` is a component trigger scoped to ``script`` items."""
    schema_dir = _write_schema(
        tmp_path,
        "script.json",
        {
            "script": {
                "action": {},
                "condition": {},
                "schemas": {
                    "CONFIG_SCHEMA": {
                        "schema": {
                            "config_vars": {
                                "id": {"key": "Required", "type": "string"},
                                "mode": {"key": "Optional", "type": "string"},
                                "on_stop": {"key": "Optional", "type": "trigger"},
                                "then": {"type": "trigger"},
                            },
                        },
                    },
                },
            },
        },
    )
    result = sync_components.build_automations(
        restrictive_references=set(), schema_dir=schema_dir, component_ids={"script"}
    )
    triggers = {t["id"]: t for t in result["triggers"]}
    assert set(triggers) == {"script.on_stop"}
    assert triggers["script.on_stop"]["applies_to"] == ["script"]
    assert triggers["script.on_stop"]["is_device_level"] is False
    assert triggers["script.on_stop"]["config_entries"] == []


def _committed_triggers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ids: list[str]) -> None:
    """Point the sync at a committed automations index carrying trigger *ids*."""
    index = tmp_path / "automations.index.json"
    index.write_text(json.dumps({"triggers": [{"id": trigger_id} for trigger_id in ids]}))
    monkeypatch.setattr(sync_components, "_AUTOMATIONS_INDEX_FILE", index)
    live = {"sun": frozenset({("on_sunrise", False)}), "esphome": frozenset({("on_boot", True)})}
    monkeypatch.setattr(
        sync_components, "_live_trigger_singles", lambda top_key: live.get(top_key, frozenset())
    )


def test_vanished_live_trigger_fails_the_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _committed_triggers(tmp_path, monkeypatch, ["sun.on_sunrise", "on_boot", "cover.on_open"])
    with pytest.raises(SystemExit, match=r"(?s)on_boot.*sun\.on_sunrise") as exc:
        sync_components._fail_on_vanished_live_triggers([])
    assert "cover.on_open" not in str(exc.value)


def test_upstream_removed_or_emitted_triggers_pass_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _committed_triggers(tmp_path, monkeypatch, ["sun.on_sunrise", "cover.on_open"])
    sync_components._fail_on_vanished_live_triggers([{"id": "sun.on_sunrise"}])


def test_allow_dropped_triggers_skips_the_vanished_trigger_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _committed_triggers(tmp_path, monkeypatch, ["sun.on_sunrise"])
    monkeypatch.setattr(sync_components, "_fail_on_unhandled_schema_shapes", lambda: None)
    sync_components._guard_automations({"triggers": []}, allow_dropped_triggers=True)
    with pytest.raises(SystemExit, match="--allow-dropped-triggers"):
        sync_components._guard_automations({"triggers": []}, allow_dropped_triggers=False)

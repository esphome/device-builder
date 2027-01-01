"""Coverage for the Device Builder MCP tools."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock

import pytest

import esphome_device_builder.api.mcp.tools as mcp_tools
from esphome_device_builder.api.mcp.tools import TOOLS, _check_configuration
from esphome_device_builder.controllers.automations import AutomationsController
from esphome_device_builder.controllers.boards import BoardCatalog
from esphome_device_builder.helpers.api import CommandError
from esphome_device_builder.helpers.text import text_hash
from esphome_device_builder.models import (
    LOCATION_FIELDS,
    LOCATION_TYPES,
    AddComponentResponse,
    ComponentCatalogEntry,
    ComponentCatalogIndexEntry,
    ComponentCategory,
    DevicesResponse,
    DeviceState,
    ErrorCode,
    PagedComponentsResponse,
    StreamEvent,
    WizardResponse,
)

from ..conftest import (
    McpStubDeviceBuilder,
    make_device,
)
from .conftest import (
    mcp_call,
    mcp_call_json,
    validate_stub,
)

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")

_DUMMY_ARGUMENT = {"string": "x", "object": {}, "integer": 1, "boolean": True, "array": []}


def _minimal(prop: dict[str, Any]) -> Any:
    """Build a value the schema *prop* accepts, filling only required keys."""
    if "enum" in prop:
        return prop["enum"][0]
    if "properties" in prop:
        return {key: _minimal(prop["properties"][key]) for key in prop["required"]}
    return _DUMMY_ARGUMENT[prop["type"]]


_SECRET_REFUSING_TOOLS = [
    pytest.param(
        name,
        {
            key: _minimal(tool.schema["properties"][key])
            for key in tool.schema["required"]
            if key != "configuration"
        },
        id=name,
    )
    for name, tool in TOOLS.items()
    if "configuration" in tool.schema["properties"] and name != "get_config"
]


# ---------------------------------------------------------------------------
# Annotations
# ---------------------------------------------------------------------------


def test_read_only_tools() -> None:
    """A client may run these unconfirmed, so a tool joins only if it changes nothing."""
    assert {name for name, tool in TOOLS.items() if tool.read_only} == {
        "get_automation_docs",
        "get_available_automations",
        "get_component",
        "get_config",
        "get_config_components",
        "get_job",
        "get_logs",
        "list_automations",
        "list_devices",
        "list_secret_names",
        "search_boards",
        "search_components",
        "validate_config",
    }


# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "secrets.yaml",
        "SECRETS.YAML",
        "./Secrets.yaml",
        "secrets.yml",
        "secrets.yaml.",
        "secrets.yaml ",
        "secrets.yaml::$DATA",
        "SECRET~1.YAM",
        "\u017fecrets.yaml",
        "notes.txt",
        "../x.yaml",
        "sub/kitchen.yaml",
    ],
)
async def test_check_configuration_refuses_every_secrets_spelling(
    mcp_db: McpStubDeviceBuilder, name: str
) -> None:
    with pytest.raises(CommandError) as excinfo:
        await _check_configuration(mcp_db, name, allow_secrets=False)
    assert excinfo.value.code is ErrorCode.INVALID_ARGS
    await _check_configuration(mcp_db, "kitchen.yaml", allow_secrets=False)
    await _check_configuration(mcp_db, None, allow_secrets=False)


async def test_check_configuration_takes_a_device_below_the_devices_folder(
    mcp_db: McpStubDeviceBuilder,
) -> None:
    await _check_configuration(mcp_db, "devices/lights/desk.yaml", allow_secrets=False)
    for refused in ("common/base.yaml", "secrets.ci.yaml", "devices/garage/secrets.yaml"):
        with pytest.raises(CommandError):
            await _check_configuration(mcp_db, refused, allow_secrets=False)


async def test_check_configuration_can_allow_the_secrets_file_but_never_another_type(
    mcp_db: McpStubDeviceBuilder,
) -> None:
    await _check_configuration(mcp_db, "secrets.yaml", allow_secrets=True)
    for refused in (
        "notes.txt",
        "packages/secrets.yaml",
        "SECRETS.YAML",
        "secrets.yaml.",
        "secrets.yml",
    ):
        with pytest.raises(CommandError):
            await _check_configuration(mcp_db, refused, allow_secrets=True)


@pytest.mark.parametrize(
    "spelling",
    [
        "devices./lights/desk.yaml",
        "devices /lights/desk.yaml",
        "devices/lights./desk.yaml",
        "devices/li:ghts/desk.yaml",
        "devices/li\x00ghts/desk.yaml",
        "devices//lights/desk.yaml",
        "devices/./lights/desk.yaml",
        "devices/x/../lights/desk.yaml",
        "devices/.hidden/desk.yaml",
        "devices\\lights\\desk.yaml",
        "/devices/lights/desk.yaml",
    ],
)
async def test_get_config_refuses_a_non_canonical_spelling_of_a_nested_device(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, spelling: str
) -> None:
    handler = AsyncMock(return_value="logger:\n")
    mcp_db.command_handlers["devices/get_config"] = handler
    is_error, text = await mcp_call(mcp_client, "get_config", {"configuration": spelling})
    assert is_error
    assert text == "invalid_args: configuration must be a device .yaml filename"
    handler.assert_not_awaited()


@posix_only
@pytest.mark.parametrize(
    ("link", "target"),
    [
        ("devices/s.yaml", "../secrets.yaml"),
        ("devices/garage/s.yaml", "secrets.yaml"),
        ("devices/old.yaml", "../archive/old.yaml"),
        ("devices/base.yaml", "../common/base.yaml"),
        ("devices/arch", "../archive"),
        ("devices/escape.yaml", "/etc/hostname"),
        ("hidden.yaml", ".esphome/build.yaml"),
        # A top-level symlink is a device to the scanner, but a tool would edit the package.
        ("pkg.yaml", "common/base.yaml"),
    ],
)
async def test_a_symlink_cannot_point_a_tool_at_another_config_file(
    mcp_client: Any,
    mcp_db: McpStubDeviceBuilder,
    tmp_path: Path,
    link: str,
    target: str,
) -> None:
    for rel in ("secrets.yaml", "devices/garage/secrets.yaml", "archive/old.yaml"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("wifi_password: hunter2\n", encoding="utf-8")
    for rel in ("common/base.yaml", ".esphome/build.yaml"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("logger:\n", encoding="utf-8")
    (tmp_path / link).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / link).symlink_to(target)
    configuration = "devices/arch/old.yaml" if link == "devices/arch" else link
    handler = AsyncMock(return_value="wifi_password: hunter2\n")
    mcp_db.command_handlers["devices/get_config"] = handler

    is_error, text = await mcp_call(mcp_client, "get_config", {"configuration": configuration})

    assert is_error
    assert text == "invalid_args: configuration must be a device .yaml filename"
    handler.assert_not_awaited()


@posix_only
async def test_a_symlink_to_another_device_reaches_the_tool(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, tmp_path: Path
) -> None:
    (tmp_path / "devices/lights").mkdir(parents=True)
    (tmp_path / "devices/lights/desk.yaml").write_text("logger:\n", encoding="utf-8")
    (tmp_path / "desk-link.yaml").symlink_to("devices/lights/desk.yaml")
    handler = AsyncMock(return_value="logger:\n")
    mcp_db.command_handlers["devices/get_config"] = handler

    for configuration in ("devices/lights/desk.yaml", "desk-link.yaml"):
        is_error, _ = await mcp_call(mcp_client, "get_config", {"configuration": configuration})
        assert not is_error

    assert handler.await_count == 2


@pytest.mark.parametrize("spelling", ["secrets.yaml", "secrets.yml", "SECRETS.YAML"])
@pytest.mark.parametrize(("tool", "extra"), _SECRET_REFUSING_TOOLS)
async def test_secrets_file_is_refused_by_every_tool_but_get_config(
    mcp_client: Any, tool: str, extra: dict[str, Any], spelling: str
) -> None:
    is_error, text = await mcp_call(mcp_client, tool, {"configuration": spelling} | extra)
    assert is_error
    assert text == "invalid_args: secrets.yaml is read with get_config and changed with set_secret"


@pytest.mark.parametrize("spelling", ["secrets.yml", "SECRETS.YAML", "packages/secrets.yaml"])
async def test_get_config_reads_only_the_canonical_secrets_name(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, spelling: str
) -> None:
    handler = AsyncMock(return_value="wifi_password: hunter2\n")
    mcp_db.command_handlers["devices/get_config"] = handler
    is_error, text = await mcp_call(mcp_client, "get_config", {"configuration": spelling})
    assert is_error
    assert text == "invalid_args: secrets.yaml is read with get_config and changed with set_secret"
    handler.assert_not_awaited()


async def test_get_config_reads_the_secrets_file(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(return_value="wifi_password: hunter2\n")
    mcp_db.command_handlers["devices/get_config"] = handler
    is_error, text = await mcp_call(mcp_client, "get_config", {"configuration": "secrets.yaml"})
    assert not is_error
    assert text == "wifi_password: hunter2\n"


# ---------------------------------------------------------------------------
# Device and config tools
# ---------------------------------------------------------------------------


async def test_list_devices_keeps_scalar_fields_only(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    online = make_device(
        "kitchen",
        state=DeviceState.ONLINE,
        loaded_integrations=["api", "wifi"],
        has_pending_changes=False,
    )
    mcp_db.command_handlers["devices/list"] = AsyncMock(
        return_value=DevicesResponse(configured=[online, make_device("porch")], importable=[])
    )
    rows = await mcp_call_json(mcp_client, "list_devices")
    assert [row["configuration"] for row in rows] == ["kitchen.yaml", "porch.yaml"]
    assert rows[0]["state"] == "online"
    assert rows[0]["has_pending_changes"] is False
    assert not any(isinstance(value, list) for row in rows for value in row.values())


async def test_get_config_returns_yaml_verbatim(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(return_value="esphome:\n  name: kitchen\n")
    mcp_db.command_handlers["devices/get_config"] = handler
    assert await mcp_call(mcp_client, "get_config", {"configuration": "kitchen.yaml"}) == (
        False,
        "esphome:\n  name: kitchen\n",
    )
    assert handler.await_args.kwargs["configuration"] == "kitchen.yaml"
    assert handler.await_args.kwargs["message_id"] == "mcp"


async def test_update_config_forwards_content(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(return_value=None)
    mcp_db.command_handlers["devices/update_config"] = handler
    assert await mcp_call(
        mcp_client,
        "update_config",
        {"configuration": "kitchen.yaml", "content": "esphome: {}", "expected": "a: 1\n"},
    ) == (False, "Saved kitchen.yaml")
    assert handler.await_args.kwargs["content"] == "esphome: {}"
    assert handler.await_args.kwargs["expected"] == "a: 1\n"


async def test_update_config_cannot_write_a_file_it_has_not_read(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(return_value=None)
    mcp_db.command_handlers["devices/update_config"] = handler
    is_error, text = await mcp_call(
        mcp_client, "update_config", {"configuration": "kitchen.yaml", "content": "esphome: {}"}
    )
    assert is_error
    assert text.startswith("invalid_args: ")
    assert "expected" in text
    handler.assert_not_awaited()


async def test_update_config_forwards_expected_and_surfaces_a_stale_read(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(
        side_effect=CommandError(ErrorCode.PRECONDITION_FAILED, "kitchen.yaml changed")
    )
    mcp_db.command_handlers["devices/update_config"] = handler
    assert await mcp_call(
        mcp_client,
        "update_config",
        {"configuration": "kitchen.yaml", "content": "b: 2\n", "expected": "a: 1\n"},
    ) == (True, "precondition_failed: kitchen.yaml changed")
    assert handler.await_args.kwargs["expected"] == "a: 1\n"


def _devices_on_disk(mcp_db: McpStubDeviceBuilder, text: str) -> dict[str, str]:
    """Back ``mcp_db.devices.rewrite_yaml`` with an in-memory file, returned for assertions."""
    file = {"text": text}

    async def rewrite_yaml(_configuration: str, rewrite: Any, *, message: str) -> Any:
        file["text"], result = rewrite(file["text"])
        file["message"] = message
        return result

    mcp_db.devices = SimpleNamespace(rewrite_yaml=rewrite_yaml)
    return file


async def test_get_config_with_hash_returns_yaml_and_sha256(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    mcp_db.command_handlers["devices/get_config"] = AsyncMock(return_value="a: 1\n")
    is_error, text = await mcp_call(
        mcp_client, "get_config", {"configuration": "kitchen.yaml", "with_hash": True}
    )
    assert not is_error
    assert json.loads(text) == {"yaml": "a: 1\n", "sha256": text_hash("a: 1\n")}


async def test_update_config_with_expected_hash_writes_while_the_hash_matches(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    file = _devices_on_disk(mcp_db, "a: 1\n")
    assert await mcp_call(
        mcp_client,
        "update_config",
        {"configuration": "kitchen.yaml", "content": "b: 2\n", "expected_hash": text_hash("a: 1")},
    ) == (False, "Saved kitchen.yaml")
    assert file == {"text": "b: 2\n", "message": "Edit kitchen.yaml"}


async def test_update_config_with_a_stale_hash_writes_nothing(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    file = _devices_on_disk(mcp_db, "a: 1\n")
    is_error, text = await mcp_call(
        mcp_client,
        "update_config",
        {"configuration": "kitchen.yaml", "content": "b: 2\n", "expected_hash": "stale"},
    )
    assert is_error
    assert text.startswith("precondition_failed: ")
    assert file == {"text": "a: 1\n"}


async def test_update_config_refuses_both_expected_and_expected_hash(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(return_value=None)
    mcp_db.command_handlers["devices/update_config"] = handler
    is_error, text = await mcp_call(
        mcp_client,
        "update_config",
        {
            "configuration": "kitchen.yaml",
            "content": "b: 2\n",
            "expected": "a: 1\n",
            "expected_hash": text_hash("a: 1\n"),
        },
    )
    assert is_error
    assert text.startswith("invalid_args: ")
    handler.assert_not_awaited()


async def test_edit_config_applies_edits_in_order_and_returns_the_new_hash(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    file = _devices_on_disk(mcp_db, "a: 1\nb: 2\n")
    is_error, text = await mcp_call(
        mcp_client,
        "edit_config",
        {
            "configuration": "kitchen.yaml",
            "edits": [
                {"old_text": "a: 1", "new_text": "a: 3"},
                {"old_text": "a: 3\nb: 2", "new_text": "c: 4"},
            ],
            "expected_hash": text_hash("a: 1\nb: 2\n"),
        },
    )
    assert not is_error
    assert file == {"text": "c: 4\n", "message": "Edit kitchen.yaml"}
    assert json.loads(text) == {"sha256": text_hash("c: 4\n")}


@pytest.mark.parametrize(
    ("old_text", "found"),
    [("absent", "0 times"), ("dup", "2 or more times")],
)
async def test_edit_config_writes_nothing_unless_old_text_occurs_once(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, old_text: str, found: str
) -> None:
    file = _devices_on_disk(mcp_db, "a: 1\nb: dup\nc: dup\n")
    is_error, text = await mcp_call(
        mcp_client,
        "edit_config",
        {
            "configuration": "kitchen.yaml",
            "edits": [
                {"old_text": "a: 1", "new_text": "a: 2"},
                {"old_text": old_text, "new_text": "x"},
            ],
            "expected_hash": text_hash("a: 1\nb: dup\nc: dup\n"),
        },
    )
    assert is_error
    assert text.startswith(f"precondition_failed: kitchen.yaml: edit 1 old_text occurs {found},")
    assert file == {"text": "a: 1\nb: dup\nc: dup\n"}


async def test_edit_config_counts_overlapping_matches(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    file = _devices_on_disk(mcp_db, "aaa\n")
    is_error, text = await mcp_call(
        mcp_client,
        "edit_config",
        {
            "configuration": "kitchen.yaml",
            "edits": [{"old_text": "aa", "new_text": "b"}],
            "expected_hash": text_hash("aaa\n"),
        },
    )
    assert is_error
    assert text.startswith("precondition_failed: kitchen.yaml: edit 0 old_text occurs 2 or more ")
    assert file == {"text": "aaa\n"}


@pytest.mark.parametrize("empty", ["", " \n"])
async def test_edit_config_points_an_empty_file_at_update_config(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, empty: str
) -> None:
    file = _devices_on_disk(mcp_db, empty)
    is_error, text = await mcp_call(
        mcp_client,
        "edit_config",
        {
            "configuration": "kitchen.yaml",
            "edits": [{"old_text": "\n", "new_text": "a: 1\n"}],
            "expected_hash": text_hash(empty),
        },
    )
    assert is_error
    assert text.startswith("precondition_failed: kitchen.yaml is empty; ")
    assert "update_config" in text
    assert file == {"text": empty}


async def test_edit_config_with_a_stale_hash_writes_nothing(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    file = _devices_on_disk(mcp_db, "a: 1\n")
    is_error, text = await mcp_call(
        mcp_client,
        "edit_config",
        {
            "configuration": "kitchen.yaml",
            "edits": [{"old_text": "a: 1", "new_text": "a: 2"}],
            "expected_hash": "stale",
        },
    )
    assert is_error
    assert text.startswith("precondition_failed: ")
    assert file == {"text": "a: 1\n"}


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("update_config", {"content": "b: 2\n", "expected_hash": "any"}),
        ("edit_config", {"edits": [{"old_text": "a", "new_text": "b"}], "expected_hash": "any"}),
    ],
)
async def test_config_writes_are_unavailable_until_devices_load(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, tool: str, args: dict[str, Any]
) -> None:
    mcp_db.devices = None
    is_error, text = await mcp_call(mcp_client, tool, {"configuration": "kitchen.yaml", **args})
    assert is_error
    assert text == "unavailable: Devices are not loaded"


async def test_edit_config_refuses_empty_edits_and_old_text(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    file = _devices_on_disk(mcp_db, "a: 1\n")
    for edits in ([], [{"old_text": "", "new_text": "x"}]):
        is_error, text = await mcp_call(
            mcp_client,
            "edit_config",
            {
                "configuration": "kitchen.yaml",
                "edits": edits,
                "expected_hash": text_hash("a: 1\n"),
            },
        )
        assert is_error
        assert text.startswith("invalid_args: ")
    assert file == {"text": "a: 1\n"}


async def test_edit_config_requires_the_hash(mcp_client: Any, mcp_db: McpStubDeviceBuilder) -> None:
    file = _devices_on_disk(mcp_db, "a: 1\n")
    is_error, text = await mcp_call(
        mcp_client,
        "edit_config",
        {"configuration": "kitchen.yaml", "edits": [{"old_text": "a: 1", "new_text": "a: 2"}]},
    )
    assert is_error
    assert text.startswith("invalid_args: ")
    assert "expected_hash" in text
    assert file == {"text": "a: 1\n"}


async def test_add_component_returns_the_saved_yaml(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(return_value=AddComponentResponse(yaml="sensor:\n  - platform: dht\n"))
    mcp_db.command_handlers["devices/add_component"] = handler
    assert await mcp_call_json(
        mcp_client,
        "add_component",
        {"configuration": "kitchen.yaml", "component_id": "sensor.dht", "fields": {"pin": 4}},
    ) == {"yaml": "sensor:\n  - platform: dht\n"}
    assert handler.await_args.kwargs["fields"] == {"pin": 4}


async def test_validate_config_collects_stream_and_strips_ansi(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    mcp_db.command_handlers["devices/validate"] = validate_stub(
        [
            (StreamEvent.OUTPUT, "\x1b[32mINFO ok\x1b[0m\n"),
            (StreamEvent.OUTPUT, "second\r"),
            (StreamEvent.OUTPUT, "\\033[31mERROR bad\\033[0m\n"),
            (StreamEvent.RESULT, {"success": True, "code": 0}),
        ]
    )
    assert await mcp_call_json(
        mcp_client, "validate_config", {"configuration": "kitchen.yaml"}
    ) == {
        "success": True,
        "exit_code": 0,
        "output": ["INFO ok", "second", "ERROR bad"],
        "truncated": False,
    }


async def test_validate_config_removes_concealed_values(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    mcp_db.command_handlers["devices/validate"] = validate_stub(
        [
            (StreamEvent.OUTPUT, "  password: \x1b[8mhunter2secret\x1b[28m\n"),
            (StreamEvent.RESULT, {"success": True, "code": 0}),
        ]
    )
    data = await mcp_call_json(mcp_client, "validate_config", {"configuration": "kitchen.yaml"})
    assert data["output"] == ["  password: <removed>"]


async def test_validate_config_without_result_frame_is_an_error(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    mcp_db.command_handlers["devices/validate"] = validate_stub([(StreamEvent.OUTPUT, "partial\n")])
    is_error, text = await mcp_call(
        mcp_client, "validate_config", {"configuration": "kitchen.yaml"}
    )
    assert is_error
    assert text == "internal_error: Validation produced no result"


async def test_validate_config_reports_truncation(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    frames: list[tuple[str, Any]] = [(StreamEvent.OUTPUT, f"{i}\n") for i in range(60)]
    frames.append((StreamEvent.RESULT, {"success": True, "code": 0}))
    mcp_db.command_handlers["devices/validate"] = validate_stub(frames)
    data = await mcp_call_json(mcp_client, "validate_config", {"configuration": "kitchen.yaml"})
    assert data["truncated"] is True
    assert data["output"][0] == "10"
    assert len(data["output"]) == 50

    more = await mcp_call_json(
        mcp_client, "validate_config", {"configuration": "kitchen.yaml", "tail_lines": 1000}
    )
    assert more["truncated"] is False
    assert len(more["output"]) == 60


# ---------------------------------------------------------------------------
# Catalog tools
# ---------------------------------------------------------------------------


async def test_search_components_projects_index_rows(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    entry = ComponentCatalogIndexEntry(
        id="sensor.dht",
        name="DHT",
        description="Temperature",
        category="sensor",
        docs_url="https://esphome.io/components/sensor/dht",
    )
    handler = AsyncMock(return_value=PagedComponentsResponse(components=[entry], total=7))
    mcp_db.command_handlers["components/get_components"] = handler
    assert await mcp_call_json(mcp_client, "search_components", {"query": "dht"}) == {
        "total": 7,
        "components": [
            {
                "id": "sensor.dht",
                "name": "DHT",
                "description": "Temperature",
                "category": "sensor",
                "docs_url": "https://esphome.io/components/sensor/dht",
            }
        ],
    }
    assert handler.await_args.kwargs["limit"] == 20


async def test_get_component_projects_the_catalog_body(
    mcp_client: Any, mcp_catalog_db: McpStubDeviceBuilder
) -> None:
    body = await mcp_call_json(mcp_client, "get_component", {"component_id": "sensor.dht"})
    assert body["id"] == "sensor.dht"
    assert body["docs_url"].startswith("https://esphome.io/")
    entries = {entry["key"]: entry for entry in body["config_entries"]}
    assert {"pin", "model", "update_interval"} <= set(entries)
    assert "id" not in entries  # advanced
    assert {option["value"] for option in entries["model"]["options"]} >= {"DHT11", "DHT22"}
    assert not any("hidden" in entry or entry.get("advanced") for entry in entries.values())
    assert "null" not in json.dumps(body)


async def test_get_component_forwards_platform_and_board_id(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    entry = ComponentCatalogEntry(
        id="wifi", name="Wi-Fi", description="", category=ComponentCategory.CORE
    )
    handler = AsyncMock(return_value={"wifi": entry})
    mcp_db.command_handlers["components/get_component_bodies"] = handler
    await mcp_call_json(
        mcp_client,
        "get_component",
        {"component_id": "wifi", "platform": "esp32", "board_id": "esp32-c3-devkitm-1"},
    )
    assert handler.await_args.kwargs["platform"] == "esp32"
    assert handler.await_args.kwargs["board_id"] == "esp32-c3-devkitm-1"


async def test_get_component_include_advanced(
    mcp_client: Any, mcp_catalog_db: McpStubDeviceBuilder
) -> None:
    slim = await mcp_call_json(mcp_client, "get_component", {"component_id": "sensor.dht"})
    full = await mcp_call_json(
        mcp_client, "get_component", {"component_id": "sensor.dht", "include_advanced": True}
    )
    slim_keys = {entry["key"] for entry in slim["config_entries"]}
    full_keys = {entry["key"] for entry in full["config_entries"]}
    assert {"id", "setup_priority"} <= full_keys - slim_keys  # advanced, and hidden (YAML-only)
    assert len(json.dumps(full)) > len(json.dumps(slim))


async def test_get_component_keeps_a_default_of_false(
    mcp_client: Any, mcp_catalog_db: McpStubDeviceBuilder
) -> None:
    body = await mcp_call_json(
        mcp_client, "get_component", {"component_id": "wifi", "include_advanced": True}
    )
    fast_connect = next(e for e in body["config_entries"] if e["key"] == "fast_connect")
    assert fast_connect["default_value"] is False
    assert "required" not in fast_connect


async def test_get_component_unknown_is_not_found(
    mcp_client: Any, mcp_catalog_db: McpStubDeviceBuilder
) -> None:
    assert await mcp_call(mcp_client, "get_component", {"component_id": "sensor.nope"}) == (
        True,
        "not_found: Unknown component: sensor.nope",
    )


async def test_get_config_components_lists_catalog_rows_from_the_scan(
    mcp_client: Any, mcp_catalog_db: McpStubDeviceBuilder
) -> None:
    mcp_catalog_db.devices.get_by_configuration.return_value = make_device(
        "kitchen",
        component_ids=["substitutions", "esphome", "sensor", "sensor.dht", "sensor.unknown"],
    )
    rows = await mcp_call_json(
        mcp_client, "get_config_components", {"configuration": "kitchen.yaml"}
    )
    mcp_catalog_db.devices.get_by_configuration.assert_called_with("kitchen.yaml")
    # Domain keys such as ``sensor`` and unknown ids have no catalog entry.
    assert [row["id"] for row in rows] == ["substitutions", "esphome", "sensor.dht"]
    assert rows[2]["name"]
    assert rows[2]["docs_url"].startswith("https://esphome.io/")


# ---------------------------------------------------------------------------
# Device creation and secrets
# ---------------------------------------------------------------------------


async def test_search_boards_projects_index_rows(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, session_board_catalog: BoardCatalog
) -> None:
    handler = AsyncMock(side_effect=session_board_catalog.get_boards)
    mcp_db.command_handlers["boards/get_boards"] = handler
    data = await mcp_call_json(mcp_client, "search_boards", {"query": "esp32dev", "limit": 100})
    rows = data["boards"]
    assert data["total"] == len(rows)
    assert any(row["id"] == "esp32dev" for row in rows)
    assert all({"id", "name"} <= set(row) for row in rows)
    assert handler.await_args.kwargs["limit"] == 100


async def test_list_secret_names_returns_names_only(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(return_value=["api_key", "wifi_password"])
    mcp_db.command_handlers["config/get_secrets"] = handler
    assert await mcp_call_json(mcp_client, "list_secret_names") == ["api_key", "wifi_password"]


async def test_set_secret_forwards_the_key_and_value(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(return_value={"created": True})
    mcp_db.command_handlers["config/set_secret"] = handler
    assert await mcp_call_json(
        mcp_client, "set_secret", {"name": "wifi_password", "value": "hunter2"}
    ) == {
        "name": "wifi_password",
        "created": True,
    }
    assert handler.await_args.kwargs == {
        "client": handler.await_args.kwargs["client"],
        "message_id": "mcp",
        "key": "wifi_password",
        "value": "hunter2",
        "overwrite": False,
    }


async def test_set_secret_refuses_to_skip_an_existing_name_silently(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    mcp_db.command_handlers["config/set_secret"] = AsyncMock(return_value={"created": False})
    assert await mcp_call(
        mcp_client, "set_secret", {"name": "wifi_password", "value": "x", "overwrite": False}
    ) == (True, "invalid_args: wifi_password already exists; pass overwrite to replace it")


async def test_create_device_forwards_only_its_named_arguments(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    handler = AsyncMock(return_value=WizardResponse(configuration="porch.yaml"))
    mcp_db.command_handlers["devices/create"] = handler
    assert await mcp_call_json(
        mcp_client,
        "create_device",
        {"name": "porch", "friendly_name": "Porch", "board_id": "esp32dev"},
    ) == {"configuration": "porch.yaml", "warning": None}
    assert "ssid" not in handler.await_args.kwargs
    assert "psk" not in handler.await_args.kwargs
    is_error, text = await mcp_call(mcp_client, "create_device", {"name": "x", "ssid": "net"})
    assert is_error
    assert "Unknown argument: ssid" in text


# ---------------------------------------------------------------------------
# Automations
# ---------------------------------------------------------------------------


async def test_get_automation_docs_example_resolves_against_the_catalog(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    mcp_db.command_handlers["automations/get_bodies"] = AutomationsController(mcp_db).get_bodies  # type: ignore[arg-type]
    example = [{"type": "actions", "id": "light.turn_on"}]
    docs = await mcp_call_json(mcp_client, "get_automation_docs", {"refs": example})
    assert "config_entries" in docs["actions/light.turn_on"]
    is_error, text = await mcp_call(
        mcp_client, "get_automation_docs", {"refs": [{"type": "actions", "id": "nope.x"}]}
    )
    assert is_error
    assert text == "not_found: Unknown automation refs: actions/nope.x"
    for bad, must_be in (
        ({"type": "action", "id": "light.turn_on"}, "an object whose type is one of ['triggers'"),
        ({"type": "actions"}, "an object with id"),
        ({"type": "actions", "id": ""}, "an object whose id is at least 1 characters long"),
        ("actions/x", "object"),
    ):
        is_error, text = await mcp_call(mcp_client, "get_automation_docs", {"refs": [bad]})
        assert is_error
        prefix = "invalid_args: Argument refs must be a list whose item 0 is "
        assert text.startswith(prefix + must_be)


async def test_get_automation_docs_caps_the_refs_per_call(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    bodies = AsyncMock(return_value={})
    mcp_db.command_handlers["automations/get_bodies"] = bodies
    refs = [{"type": "actions", "id": f"a{i}"} for i in range(51)]
    assert await mcp_call(mcp_client, "get_automation_docs", {"refs": refs}) == (
        True,
        "invalid_args: Argument refs must be a list of at most 50 items",
    )
    bodies.assert_not_awaited()


async def test_get_automation_docs_follows_remaining_pages(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    a_ref = {"type": "actions", "id": "a"}
    b_ref = {"type": "actions", "id": "b"}
    bodies = AsyncMock(
        side_effect=[
            {"bodies": {"actions/a": {"id": "a"}}, "remaining": [b_ref]},
            {"bodies": {"actions/b": {"id": "b"}}, "remaining": []},
        ]
    )
    mcp_db.command_handlers["automations/get_bodies"] = bodies
    docs = await mcp_call_json(mcp_client, "get_automation_docs", {"refs": [a_ref, b_ref]})
    assert set(docs) == {"actions/a", "actions/b"}
    assert [c.kwargs["refs"] for c in bodies.await_args_list] == [[a_ref, b_ref], [b_ref]]


async def test_get_automation_docs_hides_advanced_fields_unless_asked(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    body = {
        "id": "x",
        "config_entries": [
            {"key": "plain"},
            {"key": "deep", "advanced": True},
            {"key": "internal", "hidden": True},
        ],
    }
    bodies = AsyncMock(return_value={"bodies": {"actions/x": body}, "remaining": []})
    mcp_db.command_handlers["automations/get_bodies"] = bodies
    refs = [{"type": "actions", "id": "x"}]
    docs = await mcp_call_json(mcp_client, "get_automation_docs", {"refs": refs})
    assert [e["key"] for e in docs["actions/x"]["config_entries"]] == ["plain"]
    docs = await mcp_call_json(
        mcp_client, "get_automation_docs", {"refs": refs, "include_advanced": True}
    )
    assert [e["key"] for e in docs["actions/x"]["config_entries"]] == ["plain", "deep", "internal"]
    assert "include_advanced" not in bodies.await_args.kwargs


async def test_automation_tools_wrap_the_automation_commands(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    location = {"kind": "script", "id": "script_0"}
    parsed = [
        {
            "location": location,
            "label": "blink",
            "raw_yaml": "script:\n",
            "automation": {"trigger": {"id": "script"}},
        }
    ]
    parse = AsyncMock(return_value=parsed)
    mcp_db.command_handlers["automations/parse"] = parse
    mcp_db.command_handlers["automations/get_available"] = AsyncMock(
        return_value={"triggers": ["on_boot"], "actions": ["light.turn_on"], "scripts": []}
    )
    bodies = AsyncMock(
        return_value={
            "bodies": {"actions/light.turn_on": {"id": "light.turn_on"}},
            "remaining": [],
        }
    )
    mcp_db.command_handlers["automations/get_bodies"] = bodies
    delete = AsyncMock(return_value={"yaml_diff": {"fromLine": 2, "toLine": 2, "replacement": ""}})
    mcp_db.command_handlers["automations/delete"] = delete
    mcp_db.command_handlers["devices/validate"] = validate_stub(
        [
            (StreamEvent.OUTPUT, "  script.execute: blink"),
            (StreamEvent.OUTPUT, "  Couldn't find ID 'blink'"),
            (StreamEvent.RESULT, {"success": False, "code": 2}),
        ]
    )

    listed = await mcp_call_json(mcp_client, "list_automations", {"configuration": "kitchen.yaml"})
    assert listed == [{"location": location, "label": "blink", "raw_yaml": "script:\n"}]
    available = await mcp_call_json(
        mcp_client, "get_available_automations", {"configuration": "kitchen.yaml"}
    )
    assert available == {"triggers": ["on_boot"], "actions": ["light.turn_on"], "scripts": []}
    refs = [{"type": "actions", "id": "light.turn_on"}]
    docs = await mcp_call_json(mcp_client, "get_automation_docs", {"refs": refs})
    assert docs == {"actions/light.turn_on": {"id": "light.turn_on"}}
    assert bodies.await_args.kwargs["refs"] == refs
    assert await mcp_call_json(
        mcp_client,
        "delete_automation",
        {"configuration": "kitchen.yaml", "location": location, "expected": "script:\n"},
    ) == {
        "configuration": "kitchen.yaml",
        "yaml_diff": {"fromLine": 2, "toLine": 2, "replacement": ""},
        "validation": {
            "success": False,
            "exit_code": 2,
            "output": ["  script.execute: blink", "  Couldn't find ID 'blink'"],
            "truncated": False,
        },
    }
    assert delete.await_args.kwargs == {
        "client": ANY,
        "message_id": ANY,
        "configuration": "kitchen.yaml",
        "location": location,
        "expected": "script:\n",
        "save": True,
    }


_UPSERT_LOCATION = {"kind": "device_on", "trigger": "on_boot"}
_UPSERT_TREE = {
    "trigger_params": {"priority": 600},
    "actions": [
        {
            "action_id": "if",
            "conditions": [
                {"condition_id": "and", "children": [{"condition_id": "wifi.connected"}]}
            ],
            "children": {"then": [{"action_id": "light.turn_on", "params": {"id": "led"}}]},
        },
        {"action_id": "my_ext.blink", "unknown": True, "raw_body": {"pin": 4}},
    ],
}
_UPSERT_DIFF = {"fromLine": 3, "toLine": 2, "replacement": "  on_boot:\n"}
_UPSERT_ARGS = {
    "configuration": "kitchen.yaml",
    "location": _UPSERT_LOCATION,
    "automation": _UPSERT_TREE,
}


def _stub_upsert(mcp_db: McpStubDeviceBuilder) -> AsyncMock:
    upsert = AsyncMock(return_value={"yaml_diff": _UPSERT_DIFF})
    mcp_db.command_handlers["automations/upsert"] = upsert
    return upsert


async def test_upsert_automation_saves_through_the_command(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    upsert = _stub_upsert(mcp_db)
    calls: list[str] = []

    async def record_upsert(**_kwargs: Any) -> dict[str, Any]:
        calls.append("upsert")
        return {"yaml_diff": _UPSERT_DIFF}

    upsert.side_effect = record_upsert

    async def validate(
        *, client: Any, message_id: str, configuration: str, show_secrets: bool
    ) -> None:
        calls.append(f"validate {configuration}")
        assert show_secrets is False
        await client.send_event(message_id, StreamEvent.OUTPUT, "INFO Configuration is valid!")
        await client.send_event(message_id, StreamEvent.RESULT, {"success": True, "code": 0})

    mcp_db.command_handlers["devices/validate"] = validate
    assert await mcp_call_json(mcp_client, "upsert_automation", _UPSERT_ARGS) == {
        "configuration": "kitchen.yaml",
        "yaml_diff": _UPSERT_DIFF,
        "validation": {
            "success": True,
            "exit_code": 0,
            "output": ["INFO Configuration is valid!"],
            "truncated": False,
        },
    }
    assert calls == ["upsert", "validate kitchen.yaml"]
    assert upsert.await_args.kwargs == {
        "client": ANY,
        "message_id": ANY,
        "configuration": "kitchen.yaml",
        "location": _UPSERT_LOCATION,
        "automation": _UPSERT_TREE,
        "save": True,
    }
    upsert.side_effect = CommandError(ErrorCode.PRECONDITION_FAILED, "already holds one")
    assert await mcp_call(
        mcp_client, "upsert_automation", {**_UPSERT_ARGS, "expected": "stale\n"}
    ) == (True, "precondition_failed: already holds one")
    assert upsert.await_args.kwargs["expected"] == "stale\n"


async def test_upsert_automation_reports_esphome_errors(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    _stub_upsert(mcp_db)
    mcp_db.command_handlers["devices/validate"] = validate_stub(
        [
            (StreamEvent.OUTPUT, "\x1b[31m[switch_id] is an invalid option for [switch.turn_off]"),
            (StreamEvent.RESULT, {"success": False, "code": 2}),
        ]
    )
    reply = await mcp_call_json(mcp_client, "upsert_automation", _UPSERT_ARGS)
    assert reply["yaml_diff"] == _UPSERT_DIFF
    assert reply["validation"] == {
        "success": False,
        "exit_code": 2,
        "output": ["[switch_id] is an invalid option for [switch.turn_off]"],
        "truncated": False,
    }


async def test_upsert_automation_validation_is_null_past_the_budget(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_tools, "_CALL_BUDGET", 0.05)
    _stub_upsert(mcp_db)
    outcome: list[str] = []

    async def validate(**_kwargs: Any) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            outcome.append("cancelled")
            raise
        outcome.append("finished")

    mcp_db.command_handlers["devices/validate"] = validate
    assert await mcp_call_json(mcp_client, "upsert_automation", _UPSERT_ARGS) == {
        "configuration": "kitchen.yaml",
        "yaml_diff": _UPSERT_DIFF,
        "validation": None,
    }
    assert outcome == ["cancelled"]


@pytest.mark.parametrize(
    "frames",
    [
        pytest.param([(StreamEvent.OUTPUT, "Waiting for a free slot…")], id="no_verdict"),
        pytest.param([], id="silent"),
    ],
)
async def test_upsert_automation_validation_is_null_without_a_verdict(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, frames: list[tuple[str, Any]]
) -> None:
    _stub_upsert(mcp_db)
    mcp_db.command_handlers["devices/validate"] = validate_stub(frames)
    reply = await mcp_call_json(mcp_client, "upsert_automation", _UPSERT_ARGS)
    assert reply["yaml_diff"] == _UPSERT_DIFF
    assert reply["validation"] is None


async def test_upsert_automation_budget_counts_the_write(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_tools, "_CALL_BUDGET", 0.05)

    async def slow_upsert(**_kwargs: Any) -> dict[str, Any]:
        await asyncio.sleep(0.1)
        return {"yaml_diff": _UPSERT_DIFF}

    mcp_db.command_handlers["automations/upsert"] = slow_upsert
    outcome: list[str] = []

    async def validate(**_kwargs: Any) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            outcome.append("cancelled")
            raise

    mcp_db.command_handlers["devices/validate"] = validate
    reply = await mcp_call_json(mcp_client, "upsert_automation", _UPSERT_ARGS)
    assert reply == {"configuration": "kitchen.yaml", "yaml_diff": _UPSERT_DIFF, "validation": None}
    assert outcome == ["cancelled"]


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(
            CommandError(ErrorCode.UNAVAILABLE, "devices/validate is not available"),
            id="refused",
        ),
        pytest.param(OSError(24, "Too many open files"), id="spawn_failed"),
    ],
)
async def test_upsert_automation_validation_is_null_when_the_run_fails(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, failure: Exception
) -> None:
    _stub_upsert(mcp_db)
    mcp_db.command_handlers["devices/validate"] = AsyncMock(side_effect=failure)
    reply = await mcp_call_json(mcp_client, "upsert_automation", _UPSERT_ARGS)
    assert reply["yaml_diff"] == _UPSERT_DIFF
    assert reply["validation"] is None


async def test_upsert_automation_does_not_validate_a_refused_write(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    mcp_db.command_handlers["automations/upsert"] = AsyncMock(
        side_effect=CommandError(ErrorCode.PRECONDITION_FAILED, "already holds one")
    )
    validate = AsyncMock()
    mcp_db.command_handlers["devices/validate"] = validate
    assert await mcp_call(mcp_client, "upsert_automation", _UPSERT_ARGS) == (
        True,
        "precondition_failed: already holds one",
    )
    validate.assert_not_awaited()


@pytest.mark.parametrize(
    ("arguments", "fragment"),
    [
        pytest.param(
            {"location": {"kind": "on_boot"}, "automation": _UPSERT_TREE},
            "Argument location must be an object whose kind is one of " + str(list(LOCATION_TYPES)),
            id="kind",
        ),
        pytest.param(
            {"location": _UPSERT_LOCATION, "automation": _UPSERT_TREE | {"trigger_id": "on_boot"}},
            "Argument automation must be an object without trigger_id",
            id="trigger_id",
        ),
        pytest.param(
            {
                "location": _UPSERT_LOCATION,
                "automation": {"actions": [{"action_id": "if", "conditions": [{"params": {}}]}]},
            },
            "Argument automation must be an object whose actions is a list whose item 0 is "
            "an object whose conditions is a list whose item 0 is an object with condition_id",
            id="condition_id",
        ),
    ],
)
async def test_upsert_automation_refuses_a_malformed_shape(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder, arguments: dict[str, Any], fragment: str
) -> None:
    upsert = AsyncMock()
    mcp_db.command_handlers["automations/upsert"] = upsert
    is_error, text = await mcp_call(
        mcp_client, "upsert_automation", {"configuration": "kitchen.yaml"} | arguments
    )
    assert is_error
    assert text == f"invalid_args: {fragment}"
    upsert.assert_not_awaited()


@pytest.mark.parametrize("tool", ["upsert_automation", "delete_automation"])
def test_location_schema_covers_every_location_field(tool: str) -> None:
    fields = set().union(*LOCATION_FIELDS.values())
    assert set(TOOLS[tool].schema["properties"]["location"]["properties"]) == fields


async def test_delete_automation_cannot_delete_what_it_was_not_shown(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    delete = AsyncMock(
        side_effect=CommandError(ErrorCode.PRECONDITION_FAILED, "the automation changed")
    )
    mcp_db.command_handlers["automations/delete"] = delete
    location = {"kind": "script", "id": "script_0"}
    is_error, text = await mcp_call(
        mcp_client, "delete_automation", {"configuration": "kitchen.yaml", "location": location}
    )
    assert is_error
    assert text.startswith("invalid_args: ") and "expected" in text
    delete.assert_not_awaited()
    assert await mcp_call(
        mcp_client,
        "delete_automation",
        {"configuration": "kitchen.yaml", "location": location, "expected": "stale\n"},
    ) == (True, "precondition_failed: the automation changed")

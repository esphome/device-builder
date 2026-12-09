"""Coverage for the ``get_logs`` MCP tool."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from esphome_device_builder.helpers.api import CommandError
from esphome_device_builder.models import ErrorCode, StreamEvent

from ..conftest import McpStubDeviceBuilder, make_device
from .conftest import mcp_call, mcp_call_json

_LINES = [
    "\\033[32mINFO Starting log output from kitchen.local using esphome API\\033[0m",
    "\\033[32mINFO Successfully connected to kitchen @ 10.0.0.5 in 0.040s\\033[0m",
    "[12:00:00.001]\\033[0;35m[C][logger:051]: Logger:\\033[0m",
    "[12:00:00.001]\\033[0;35m[C][logger:051]:   Max Level: DEBUG\\033[0m",
    "[12:00:01.100]\\033[0;36m[D][AirConditioner:120]: power frame accepted\\033[0m",
    "[12:00:01.200]\\033[0;36m[D][sensor:104]: 'Temp': Sending state 21.5\\033[0m",
    "[12:00:01.300]\\033[0;33m[W][StatusData:042]\\033[1;31m[loop]\\033[0;33m: crc\\033[0m",
    "[12:00:01.400]\\033[0;31m[E][AirConditioner:200]: no reply\\033[0m",
    "[12:00:01.500][VV][api.service:500]: raw",
]


class _LogsStub:
    """A ``devices/logs`` stand-in that emits *lines*, then hangs or exits with *code*."""

    def __init__(self, lines: list[str], *, code: int | None = None) -> None:
        self.lines = lines
        self.code = code
        self.kwargs: dict[str, Any] = {}
        self.cancelled = False

    async def __call__(self, *, client: Any, message_id: str, **kwargs: Any) -> None:
        self.kwargs = kwargs
        for line in self.lines:
            await client.send_event(message_id, StreamEvent.OUTPUT, line)
        if self.code is not None:
            await client.send_event(
                message_id, StreamEvent.RESULT, {"success": self.code == 0, "code": self.code}
            )
            return
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
def logs_db(mcp_db: McpStubDeviceBuilder) -> McpStubDeviceBuilder:
    mcp_db.devices.get_by_configuration.return_value = make_device("kitchen")
    return mcp_db


def _header(line: str) -> str:
    """Return the ``[L][tag:n]`` part of a timestamped device line."""
    return "]".join(line.split("]")[1:3]) + "]"


def _install(db: McpStubDeviceBuilder, stub: _LogsStub) -> _LogsStub:
    db.command_handlers["devices/logs"] = stub
    return stub


async def test_get_logs_until_duration_splits_device_and_cli_lines(
    mcp_client: Any, logs_db: McpStubDeviceBuilder
) -> None:
    stub = _install(logs_db, _LogsStub(_LINES))
    data = await mcp_call_json(
        mcp_client, "get_logs", {"configuration": "kitchen.yaml", "duration": 1}
    )
    assert stub.cancelled
    assert stub.kwargs == {"configuration": "kitchen.yaml", "port": "", "no_states": True}
    assert data["stopped"] == "duration"
    assert data["exit_code"] is None
    assert data["device_lines"] == 7
    assert data["matched"] == 7
    assert data["output"][0] == "[12:00:00.001][C][logger:051]: Logger:"
    assert data["output"][4] == "[12:00:01.300][W][StatusData:042][loop]: crc"
    assert data["connection"] == [
        "INFO Starting log output from kitchen.local using esphome API",
        "INFO Successfully connected to kitchen @ 10.0.0.5 in 0.040s",
    ]
    assert data["truncated"] is False


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        pytest.param(
            {"level": "WARN"},
            ["[W][StatusData:042]", "[E][AirConditioner:200]"],
            id="level",
        ),
        pytest.param(
            {"tags": ["airconditioner", "StatusData"]},
            ["[D][AirConditioner:120]", "[W][StatusData:042]", "[E][AirConditioner:200]"],
            id="tags",
        ),
        pytest.param(
            {"tags": ["AirConditioner"], "level": "ERROR"},
            ["[E][AirConditioner:200]"],
            id="tags-and-level",
        ),
        pytest.param(
            {"level": "VERBOSE"},
            [
                "[C][logger:051]",
                "[C][logger:051]",
                "[D][AirConditioner:120]",
                "[D][sensor:104]",
                "[W][StatusData:042]",
                "[E][AirConditioner:200]",
            ],
            id="verbose-drops-very-verbose",
        ),
    ],
)
async def test_get_logs_filters(
    mcp_client: Any,
    logs_db: McpStubDeviceBuilder,
    arguments: dict[str, Any],
    expected: list[str],
) -> None:
    _install(logs_db, _LogsStub(_LINES, code=0))
    data = await mcp_call_json(
        mcp_client, "get_logs", {"configuration": "kitchen.yaml", **arguments}
    )
    assert [_header(line) for line in data["output"]] == expected
    assert data["matched"] == len(expected)
    assert data["device_lines"] == 7


async def test_get_logs_max_lines_stops_early(
    mcp_client: Any, logs_db: McpStubDeviceBuilder
) -> None:
    stub = _install(logs_db, _LogsStub(_LINES))
    data = await mcp_call_json(
        mcp_client,
        "get_logs",
        {"configuration": "kitchen.yaml", "duration": 300, "max_lines": 2, "level": "DEBUG"},
    )
    assert stub.cancelled
    assert data["stopped"] == "max_lines"
    assert data["matched"] == 2
    assert len(data["output"]) == 2


async def test_get_logs_tail_lines_keeps_the_last(
    mcp_client: Any, logs_db: McpStubDeviceBuilder
) -> None:
    _install(logs_db, _LogsStub(_LINES, code=0))
    data = await mcp_call_json(
        mcp_client, "get_logs", {"configuration": "kitchen.yaml", "tail_lines": 2}
    )
    assert data["output"] == [
        "[12:00:01.400][E][AirConditioner:200]: no reply",
        "[12:00:01.500][VV][api.service:500]: raw",
    ]
    assert data["truncated"] is True
    assert data["matched"] == 7


async def test_get_logs_reports_an_exited_cli(
    mcp_client: Any, logs_db: McpStubDeviceBuilder
) -> None:
    _install(logs_db, _LogsStub(["ERROR Can't resolve kitchen.local"], code=1))
    data = await mcp_call_json(mcp_client, "get_logs", {"configuration": "kitchen.yaml"})
    assert data["stopped"] == "exited"
    assert data["exit_code"] == 1
    assert data["output"] == []
    assert data["connection"] == ["ERROR Can't resolve kitchen.local"]


async def test_get_logs_forwards_port(mcp_client: Any, logs_db: McpStubDeviceBuilder) -> None:
    stub = _install(logs_db, _LogsStub([], code=0))
    await mcp_call_json(
        mcp_client, "get_logs", {"configuration": "kitchen.yaml", "port": "10.0.0.5"}
    )
    assert stub.kwargs["port"] == "10.0.0.5"


async def test_get_logs_unknown_device_is_not_found(
    mcp_client: Any, mcp_db: McpStubDeviceBuilder
) -> None:
    stub = _install(mcp_db, _LogsStub([]))
    is_error, text = await mcp_call(mcp_client, "get_logs", {"configuration": "nope.yaml"})
    assert is_error
    assert text.startswith("not_found:")
    assert stub.kwargs == {}


async def test_get_logs_stream_error_is_the_tool_error(
    mcp_client: Any, logs_db: McpStubDeviceBuilder
) -> None:
    async def failing(**_kwargs: Any) -> None:
        raise CommandError(ErrorCode.UNAVAILABLE, "no slot")

    logs_db.command_handlers["devices/logs"] = failing
    is_error, text = await mcp_call(mcp_client, "get_logs", {"configuration": "kitchen.yaml"})
    assert is_error
    assert text == "unavailable: no slot"


@pytest.mark.parametrize(
    "arguments",
    [
        {"duration": 0},
        {"duration": 301},
        {"max_lines": 0},
        {"level": "TRACE"},
        {"tags": [""]},
        {"tags": [f"t{i}" for i in range(21)]},
    ],
)
async def test_get_logs_rejects_out_of_range_arguments(
    mcp_client: Any, logs_db: McpStubDeviceBuilder, arguments: dict[str, Any]
) -> None:
    stub = _install(logs_db, _LogsStub([]))
    is_error, text = await mcp_call(
        mcp_client, "get_logs", {"configuration": "kitchen.yaml", **arguments}
    )
    assert is_error
    assert text.startswith("invalid_args:")
    assert stub.kwargs == {}

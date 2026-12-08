"""The ``get_logs`` MCP tool: a bounded, filtered capture of ``devices/logs``."""

from __future__ import annotations

import asyncio
import re
from collections import deque
from typing import TYPE_CHECKING, Any

from ...helpers.ansi import plain_lines
from ...helpers.api import CollectingClient, CommandError
from ...mcp import prop
from ...models import ErrorCode, StreamEvent
from .tools import _CONFIGURATION, _TAIL_LINES, _call, _devices, _tool

if TYPE_CHECKING:
    from ...device_builder import DeviceBuilder

# Most severe first, as the firmware's ESPHOME_LOG_LEVEL_* constants order them.
LOG_LEVELS = ("ERROR", "WARN", "INFO", "CONFIG", "DEBUG", "VERBOSE", "VERY_VERBOSE")
_LEVEL_LETTERS = dict(zip(("E", "W", "I", "C", "D", "V", "VV"), LOG_LEVELS, strict=True))
_DEFAULT_DURATION = 8
_MAX_DURATION = 300
_CLI_TAIL = 20
_MAX_TAGS = 20

# ``[12:00:00.123][D][tag:123]: text``, the line ``esphome logs`` prints per device line.
_DEVICE_LINE_RE = re.compile(
    r"^\[\d{2}:\d{2}:\d{2}(?:\.\d+)?\]\[(?P<level>VV|[EWICDV])\]\[(?P<tag>[^\]:]+)(?::\d+)?\]"
)


class LogCollector(CollectingClient):
    """Keep the last *tail* device lines passing the filters, and the CLI's own lines apart."""

    def __init__(
        self,
        tail: int,
        *,
        level: str | None = None,
        tags: list[str] | None = None,
        max_lines: int | None = None,
    ) -> None:
        super().__init__(tail=tail)
        self.cli: deque[str] = deque(maxlen=_CLI_TAIL)
        self.device_lines = 0
        self.matched = 0
        self.full = asyncio.Event()
        self._max_rank = LOG_LEVELS.index(level) if level else len(LOG_LEVELS)
        self._tags = {tag.casefold() for tag in tags} if tags else None
        self._max_lines = max_lines

    async def send_event(self, message_id: str, event: str, data: Any = None) -> None:
        if event != StreamEvent.OUTPUT:
            await super().send_event(message_id, event, data)
            return
        if self.full.is_set():
            return
        (line,) = plain_lines([data])
        if (match := _DEVICE_LINE_RE.match(line)) is None:
            if line.strip():
                self.cli.append(line)
            return
        self.device_lines += 1
        if LOG_LEVELS.index(_LEVEL_LETTERS[match["level"]]) > self._max_rank:
            return
        if self._tags is not None and match["tag"].casefold() not in self._tags:
            return
        self.matched += 1
        await super().send_event(message_id, event, line)
        if self._max_lines is not None and self.matched >= self._max_lines:
            self.full.set()


@_tool(
    "get_logs",
    "Stream a device's live logs (as the dashboard's Logs view does, over the native API "
    "or MQTT) for duration seconds, or until max_lines matching lines arrive, and return "
    "the last tail_lines of them. Filter by minimum level and by log tag, e.g. 'wifi' or "
    "'sensor'. Lines from the esphome CLI itself (connecting, errors) come back apart in "
    "connection. The call takes up to duration seconds plus the CLI's start-up.",
    {
        "configuration": _CONFIGURATION,
        "duration": prop(
            "integer",
            "Seconds to listen, counted from the call; the connect takes a few of them.",
            minimum=1,
            maximum=_MAX_DURATION,
            default=_DEFAULT_DURATION,
        ),
        "max_lines": prop(
            "integer",
            "Stop early once this many matching lines have arrived.",
            minimum=1,
            maximum=1000,
        ),
        "tail_lines": _TAIL_LINES,
        "level": prop(
            "string",
            "Keep this level and the more severe ones. The device's own logger level still "
            "caps what it sends.",
            enum=list(LOG_LEVELS),
        ),
        "tags": prop(
            "array",
            "Keep only these log tags (the name after the level, e.g. [D][wifi:123]); case "
            "is ignored.",
            items=prop("string", "A log tag.", minLength=1),
            maxItems=_MAX_TAGS,
        ),
        "port": prop("string", "'OTA' (default), a serial port, or an IP/hostname."),
    },
    ("configuration",),
)
async def _get_logs(db: DeviceBuilder, args: dict[str, Any]) -> dict[str, Any]:
    configuration = args["configuration"]
    if _devices(db).get_by_configuration(configuration) is None:
        raise CommandError(ErrorCode.NOT_FOUND, f"Device not found: {configuration}")
    collector = LogCollector(
        args["tail_lines"],
        level=args.get("level"),
        tags=args.get("tags"),
        max_lines=args.get("max_lines"),
    )
    stopped = await _capture(
        _call(
            db,
            "devices/logs",
            client=collector,
            configuration=configuration,
            port=args.get("port", ""),
            no_states=False,
        ),
        collector,
        args["duration"],
    )
    return {
        "configuration": configuration,
        "stopped": stopped,
        "exit_code": collector.result["code"] if collector.result else None,
        "device_lines": collector.device_lines,
        "matched": collector.matched,
        "output": list(collector.output),
        "truncated": collector.truncated,
        "connection": list(collector.cli),
    }


async def _capture(stream: Any, collector: LogCollector, duration: float) -> str:
    """
    Run *stream* until *duration*, *collector* fills, or the CLI exits; return which.

    A stream that fails before then re-raises its error.
    """
    run = asyncio.ensure_future(stream)
    full = asyncio.ensure_future(collector.full.wait())
    try:
        await asyncio.wait({run, full}, timeout=duration, return_when=asyncio.FIRST_COMPLETED)
    finally:
        full.cancel()
        if not run.done():
            run.cancel()
            # The stream kills and reaps its subprocess on cancel; let it finish that.
            await asyncio.wait({run})
    if collector.full.is_set():
        return "max_lines"
    if run.cancelled():
        return "duration"
    run.result()
    return "exited"

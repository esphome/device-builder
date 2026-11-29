"""``devices/validate`` WS command body."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from ...helpers.ansi import redact_concealed
from ...helpers.api import registered_stream
from ...helpers.async_ import run_in_executor
from ...helpers.device_yaml import ESPHOME_CONFIG_TIMEOUT

if TYPE_CHECKING:
    from collections.abc import Callable

    from .controller import DevicesController

# A stream holds its permit until the client drains it: a separate budget from
# ``_config_semaphore``, so both pools can be full at once on a low-RAM host.
_MAX_CONCURRENT_VALIDATES = 3
_QUEUE_TIMEOUT = 30.0
_validate_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_VALIDATES)


async def validate_config(
    controller: DevicesController,
    *,
    configuration: str,
    show_secrets: bool,
    client: Any,
    message_id: str,
) -> None:
    """
    Validate a device YAML config; streams output per-connection.

    ``show_secrets`` passes ``--show-secrets`` to ``esphome
    config`` when True so resolved ``!secret`` values appear
    in the output; when False, ANSI-conceal-wrapped secret
    runs are stripped from each line before it leaves the
    WS handler.
    """
    # ``rel_path`` resolves symlinks (blocking) - executor. Registered across that
    # await so a ``stop_stream`` landing in it cancels this task before it takes a
    # validation slot; ``stream_subprocess`` registers again.
    with registered_stream(client, message_id):
        config_path = str(await run_in_executor(controller._db.settings.rel_path, configuration))
    cmd = [*controller.state.esphome_cmd, "--dashboard", "config", config_path]
    line_transform: Callable[[str], str] | None = None
    if show_secrets:
        cmd.append("--show-secrets")
    else:
        # ``esphome config`` without ``--show-secrets`` doesn't
        # redact; it wraps each ``password|key|psk|ssid`` value
        # in the ANSI conceal SGR (8/28). Browsers don't honour
        # the escape, so the resolved secret bytes were leaking
        # plain into the validate dialog. Strip the wrapped runs
        # before the line leaves the WS handler.
        line_transform = redact_concealed
    await controller._stream_subprocess(
        cmd,
        client,
        message_id,
        line_transform=line_transform,
        slot=_validate_semaphore,
        slot_timeout=_QUEUE_TIMEOUT,
        idle_timeout=ESPHOME_CONFIG_TIMEOUT,
    )

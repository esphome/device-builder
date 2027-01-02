"""Tests for streaming-subprocess cancellation via WS ``devices/stop_stream``."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import orjson
import pytest

from esphome_device_builder.api.ws import WebSocketClient
from esphome_device_builder.controllers.devices import DevicesController, logs, validate
from esphome_device_builder.helpers.ansi import redact_concealed
from esphome_device_builder.helpers.api import CommandError
from esphome_device_builder.helpers.device_yaml import ESPHOME_CONFIG_TIMEOUT
from esphome_device_builder.models import ErrorCode

from .conftest import MakeControllerFactory


class _FakeWS:
    """Minimal WebSocket stand-in capturing sent messages."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send_str(self, payload: str) -> None:
        self.sent.append(orjson.loads(payload))

    async def close(self) -> None:
        self.closed = True


def _make_client() -> WebSocketClient:
    return WebSocketClient(_FakeWS(), MagicMock(), authenticated=True)


def _make_controller() -> DevicesController:
    """Return a DevicesController shell that ``_stream_subprocess`` can use."""
    return DevicesController.__new__(DevicesController)


async def test_register_and_cancel_stream_runs_task_to_cancellation() -> None:
    """``cancel_stream`` cancels a registered task; uncancelled stays running."""
    client = _make_client()

    async def long_running() -> None:
        await asyncio.sleep(60)

    task = asyncio.create_task(long_running())
    client.register_stream("abc", task)

    assert client.cancel_stream("abc") is True
    assert client.cancel_stream("abc") is False  # already cancelled / unregistered
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_unregister_stream_is_idempotent() -> None:
    client = _make_client()
    client.register_stream("xyz", asyncio.create_task(asyncio.sleep(0)))
    client.unregister_stream("xyz")
    client.unregister_stream("xyz")  # no error


async def test_stream_subprocess_kills_proc_on_cancel(tmp_path: Any) -> None:
    """Cancellation of the streaming task terminates the subprocess.

    Uses a tiny Python child that writes one line and then sleeps; if our
    cancel path doesn't kill it, the test would hang on ``proc.wait()``.
    """
    ctrl = _make_controller()
    client = _make_client()
    sent_events: list[tuple[str, Any]] = []

    async def capture(_mid: str, event: str, data: Any = None) -> None:
        sent_events.append((event, data))

    # Patch the send_event to record events instead of going over the wire.
    client.send_event = capture  # type: ignore[method-assign]

    script = "import sys, time\nprint('hello', flush=True)\ntime.sleep(60)\n"
    cmd = [sys.executable, "-c", script]

    async def run_stream() -> None:
        await ctrl._stream_subprocess(cmd, client, "stream-1")

    task = asyncio.create_task(run_stream())
    # Wait for the first output line so we know the proc is up.
    for _ in range(50):
        await asyncio.sleep(0.05)
        if any(ev == "output" for ev, _ in sent_events):
            break
    assert any(ev == "output" for ev, _ in sent_events), "child never produced output"

    # Cancel via the public API.
    assert client.cancel_stream("stream-1") is True

    # The task must complete promptly (proc was killed).
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5.0)

    # No "result" event on cancel — the stream task ends in CANCELLED state
    # and the frontend learns it succeeded via ``devices/stop_stream``'s
    # normal response. We only sent "output" events.
    assert all(ev == "output" for ev, _ in sent_events)


async def test_stream_subprocess_normal_completion_emits_success(tmp_path: Any) -> None:
    r"""A subprocess that exits 0 sends a non-cancelled, success=True result."""
    ctrl = _make_controller()
    client = _make_client()
    sent_events: list[tuple[str, Any]] = []

    async def capture(_mid: str, event: str, data: Any = None) -> None:
        sent_events.append((event, data))

    client.send_event = capture  # type: ignore[method-assign]

    cmd = [sys.executable, "-c", "print('done')"]
    await ctrl._stream_subprocess(cmd, client, "stream-2")

    result_events = [data for ev, data in sent_events if ev == "result"]
    assert result_events == [{"code": 0, "success": True}]


async def test_stream_subprocess_child_writes_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    """The child writes UTF-8 whatever encoding its environment defaults to."""
    monkeypatch.setenv("PYTHONUTF8", "0")
    monkeypatch.setenv("PYTHONIOENCODING", "cp1252")
    ctrl = _make_controller()
    client = _make_client()
    output: list[Any] = []

    async def capture(_mid: str, event: str, data: Any = None) -> None:
        if event == "output":
            output.append(data)

    client.send_event = capture  # type: ignore[method-assign]

    cmd = [sys.executable, "-c", r"print('28.0 \xb0C'); print('\u2582\u2584\u2586\u2588')"]
    await ctrl._stream_subprocess(cmd, client, "stream-utf8")

    assert output == ["28.0 \xb0C", "\u2582\u2584\u2586\u2588"]


async def test_stream_subprocess_swallows_non_task_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``CancelledError`` that isn't a task cancellation returns quietly, no result.

    Spawn / ``proc.wait`` can surface ``CancelledError`` while the
    task's ``cancelling()`` count is 0 (asyncio.timeout / TaskGroup
    uncancel). The handler swallows it and unregisters rather than
    propagating or emitting a ``result``.
    """
    ctrl = _make_controller()
    client = _make_client()
    sent_events: list[tuple[str, Any]] = []

    async def capture(_mid: str, event: str, data: Any = None) -> None:
        sent_events.append((event, data))

    client.send_event = capture  # type: ignore[method-assign]

    async def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(
        "esphome_device_builder.controllers.devices.logs.create_subprocess_exec", boom
    )

    # Awaited directly, not via ``task.cancel()`` — so the running
    # task's ``cancelling()`` is 0 when the except branch checks it.
    await ctrl._stream_subprocess([sys.executable, "-c", "pass"], client, "stream-x")

    assert sent_events == []
    assert "stream-x" not in client._stream_tasks


async def test_stream_subprocess_emits_carriage_return_progress_lines() -> None:
    r"""`\r` progress lines reach the client as separate events.

    Pre-fix the consumer used the ``StreamReader`` default
    ``async for``, which only splits on ``\n``. esptool's
    ``Writing at 0x... (5%)\r`` lines piled up in the buffer
    until the next newline arrived — usually only when the
    operation finished — so the user saw a long pause then a wall
    of progress lines. With the shared ``iter_lines_with_progress``
    splitter, each ``\r``-terminated chunk surfaces as its own
    ``output`` event live.
    """
    ctrl = _make_controller()
    client = _make_client()
    sent_events: list[tuple[str, Any]] = []

    async def capture(_mid: str, event: str, data: Any = None) -> None:
        sent_events.append((event, data))

    client.send_event = capture  # type: ignore[method-assign]

    # Subprocess prints three progress chunks separated by ``\r``,
    # then a normal ``\n``-terminated completion line. Without the
    # ``\r`` splitter all four would arrive as one event after the
    # subprocess finished.
    #
    # Write through ``sys.stdout.buffer`` (binary mode) so Windows'
    # text-mode CRLF translation doesn't turn the trailing ``\n``
    # into ``\r\n`` — the helper coalesces CRLF correctly, but
    # binary-mode writes keep the test asserting on exactly the
    # bytes we mean to assert on regardless of platform.
    script = (
        "import sys\n"
        "sys.stdout.buffer.write(b'5%\\r')\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stdout.buffer.write(b'50%\\r')\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stdout.buffer.write(b'100%\\r')\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stdout.buffer.write(b'done\\n')\n"
        "sys.stdout.buffer.flush()\n"
    )
    cmd = [sys.executable, "-c", script]
    await ctrl._stream_subprocess(cmd, client, "stream-cr")

    output_lines = [data for ev, data in sent_events if ev == "output"]
    # Terminators are stripped at the device-logs layer (the frontend
    # logs view appends each event as a new line; preserving ``\r``
    # would surface as visible Cs). The point is that all four lines
    # arrive as separate events, not concatenated into one.
    assert output_lines == ["5%", "50%", "100%", "done"]


async def test_cleanup_kills_running_streams() -> None:
    """A pending stream registered on a client is cancelled when the WS cleans up."""
    ctrl = _make_controller()
    client = _make_client()

    async def capture(_mid: str, _event: str, _data: Any = None) -> None: ...

    client.send_event = capture  # type: ignore[method-assign]

    cmd = [sys.executable, "-c", "import time; time.sleep(60)"]

    async def run_stream() -> None:
        await ctrl._stream_subprocess(cmd, client, "stream-3")

    task = client.create_task(run_stream())
    # Also register the stream like the real handler would (via current_task
    # inside _stream_subprocess). Give that a beat to take effect.
    for _ in range(20):
        if "stream-3" in client._stream_tasks:
            break
        await asyncio.sleep(0.05)
    assert "stream-3" in client._stream_tasks

    await client.cleanup()
    assert task.cancelled() or task.done()


# ---------------------------------------------------------------------------
# Stream-command construction (the WS handlers route into _stream_subprocess)
# ---------------------------------------------------------------------------


def _make_controller_with_settings(
    make_controller: MakeControllerFactory,
    tmp_path: Path,
    esphome_cmd: list[str],
) -> DevicesController:
    """Stand up a controller far enough to exercise ``stream_logs`` / ``validate_config``.

    Uses the shared ``make_controller`` factory and overrides
    ``rel_path`` with the bare ``Path`` constructor so these tests
    can assert the raw configuration argument in argv (for example,
    ``"kitchen.yaml"``) without ``tmp_path`` being prepended.
    """
    ctrl = make_controller(tmp_path, esphome_cmd=esphome_cmd)
    ctrl._db.settings.rel_path = Path
    return ctrl


async def test_stream_logs_command_includes_dashboard_flag(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``devices/logs`` invokes esphome with ``--dashboard`` before the subcommand.

    Without the flag ESPHome's ``ESPHomeLogFormatter`` lets ``colorama``
    strip the ANSI codes when stdout is piped to us — the dashboard log
    view ends up monochrome. The flag has to land before ``logs``
    because esphome's argparse only accepts it on the top-level parser.
    """
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.stream_logs(
        configuration="kitchen.yaml",
        port="OTA",
        client=MagicMock(),
        message_id="m1",
    )

    assert captured == [["esphome", "--dashboard", "logs", "kitchen.yaml", "--device", "OTA"]]


async def test_stream_logs_command_without_port_defaults_to_ota(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """No port given → ``--device OTA`` (regression guard for #636)."""
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.stream_logs(configuration="kitchen.yaml", client=MagicMock(), message_id="m2")

    assert captured == [["esphome", "--dashboard", "logs", "kitchen.yaml", "--device", "OTA"]]


async def test_stream_logs_command_empty_port_defaults_to_ota(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Explicit empty-string port behaves the same as no port — defaults to OTA."""
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.stream_logs(
        configuration="kitchen.yaml", port="", client=MagicMock(), message_id="m2e"
    )

    assert captured == [["esphome", "--dashboard", "logs", "kitchen.yaml", "--device", "OTA"]]


async def test_stream_logs_command_appends_no_states_when_requested(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``no_states=True`` → ``--no-states`` is appended after the device arg."""
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.stream_logs(
        configuration="kitchen.yaml",
        port="OTA",
        no_states=True,
        client=MagicMock(),
        message_id="m1-ns",
    )

    assert captured == [
        ["esphome", "--dashboard", "logs", "kitchen.yaml", "--device", "OTA", "--no-states"]
    ]


async def test_stream_logs_command_no_states_without_port(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``no_states=True`` and no ``port`` → ``--no-states`` after the OTA default."""
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.stream_logs(
        configuration="kitchen.yaml",
        no_states=True,
        client=MagicMock(),
        message_id="m2-ns",
    )

    assert captured == [
        ["esphome", "--dashboard", "logs", "kitchen.yaml", "--device", "OTA", "--no-states"]
    ]


async def test_stream_logs_command_omits_no_states_by_default(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Default ``no_states=False`` → no ``--no-states`` in argv (regression guard)."""
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.stream_logs(
        configuration="kitchen.yaml",
        port="OTA",
        client=MagicMock(),
        message_id="m3-ns",
    )

    assert captured == [["esphome", "--dashboard", "logs", "kitchen.yaml", "--device", "OTA"]]


async def test_stream_logs_splices_cache_args_for_ota(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """OTA port → ``--mdns/--dns-address-cache`` lands between ``--dashboard`` and ``logs``.

    The cache flags are parsed on esphome's top-level parser, not
    ``logs``'s — landing them after the subcommand triggers
    ``unrecognized arguments``.
    """
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    cache = ["--mdns-address-cache", "kitchen.local=192.168.1.50"]
    ctrl.get_ota_address_cache_args = lambda _configuration, _port: cache  # type: ignore[method-assign]
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.stream_logs(
        configuration="kitchen.yaml",
        port="OTA",
        client=MagicMock(),
        message_id="m-cache",
    )

    assert captured == [
        [
            "esphome",
            "--dashboard",
            "--mdns-address-cache",
            "kitchen.local=192.168.1.50",
            "logs",
            "kitchen.yaml",
            "--device",
            "OTA",
        ]
    ]


async def test_stream_logs_splices_cache_args_when_port_defaults_to_ota(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Empty port resolves to OTA *before* the cache-args lookup, so cache args still land."""
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    cache = ["--mdns-address-cache", "kitchen.local=192.168.1.50"]
    seen_ports: list[str] = []

    def fake_get(configuration: str, port: str) -> list[str]:
        seen_ports.append(port)
        return cache if port == "OTA" else []

    ctrl.get_ota_address_cache_args = fake_get  # type: ignore[method-assign]
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.stream_logs(
        configuration="kitchen.yaml", client=MagicMock(), message_id="m-defcache"
    )

    assert seen_ports == ["OTA"]
    assert captured == [
        [
            "esphome",
            "--dashboard",
            "--mdns-address-cache",
            "kitchen.local=192.168.1.50",
            "logs",
            "kitchen.yaml",
            "--device",
            "OTA",
        ]
    ]


async def test_stream_logs_no_cache_args_for_serial_port(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Serial target → no cache args even if a cached IP exists.

    ``--mdns/--dns-address-cache`` are no-ops for ``--device /dev/tty*``;
    forwarding them would just be noise on the argv.
    """
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.stream_logs(
        configuration="kitchen.yaml",
        port="/dev/ttyUSB0",
        client=MagicMock(),
        message_id="m-serial",
    )

    assert captured == [
        ["esphome", "--dashboard", "logs", "kitchen.yaml", "--device", "/dev/ttyUSB0"]
    ]


async def test_validate_config_command_includes_dashboard_flag(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``devices/validate`` invokes ``esphome --dashboard config <yaml>``."""
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.validate_config(configuration="kitchen.yaml", client=MagicMock(), message_id="m3")

    assert captured == [["esphome", "--dashboard", "config", "kitchen.yaml"]]


async def test_validate_config_omits_show_secrets_by_default(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``--show-secrets`` is not appended unless the caller explicitly opts in.

    Resolved secrets are sensitive — the legacy dashboard surfaced
    them in screenshots / live streams when ``streamer_mode`` was
    off. The new dashboard inverts the default so they only appear
    when the user actively asks for them.
    """
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    # show_secrets=False explicitly, mirroring the WS default.
    await ctrl.validate_config(
        configuration="kitchen.yaml",
        show_secrets=False,
        client=MagicMock(),
        message_id="m4",
    )

    assert captured == [["esphome", "--dashboard", "config", "kitchen.yaml"]]


async def test_validate_config_passes_show_secrets_flag_when_enabled(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``show_secrets=True`` appends ``--show-secrets`` to the esphome command."""
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        captured.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.validate_config(
        configuration="kitchen.yaml",
        show_secrets=True,
        client=MagicMock(),
        message_id="m5",
    )

    # ``--show-secrets`` lands at the end of the argv — esphome's
    # subcommand parser accepts it on the ``config`` subparser, so
    # placement after the YAML is correct.
    assert captured == [
        ["esphome", "--dashboard", "config", "kitchen.yaml", "--show-secrets"],
    ]


async def test_validate_config_off_attaches_redactor_transform(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    r"""``show_secrets=False`` wires the line transform that scrubs concealed runs.

    ``esphome config`` without ``--show-secrets`` doesn't redact —
    it wraps every ``password|key|psk|ssid`` value in the ANSI
    Concealed SGR (``\\x1b[8m...\\x1b[28m``). The escape codes pass
    through to the browser unchanged because ansi-log doesn't honour
    Concealed, so the resolved secret bytes were rendering plain in
    the validate dialog. Hand ``_stream_subprocess`` a callable that
    strips those wrapped runs so the secret never leaves the
    server.
    """
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: dict[str, Any] = {}

    async def fake_stream(
        _cmd: list[str], _client: Any, _mid: str, *, line_transform: Any = None, **_kw: Any
    ) -> None:
        captured["line_transform"] = line_transform

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.validate_config(configuration="kitchen.yaml", client=MagicMock(), message_id="m-off")

    assert captured["line_transform"] is redact_concealed


async def test_validate_config_on_passes_no_line_transform(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``show_secrets=True`` ships raw output — no redactor wired."""
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: dict[str, Any] = {}

    async def fake_stream(
        _cmd: list[str], _client: Any, _mid: str, *, line_transform: Any = None, **_kw: Any
    ) -> None:
        captured["line_transform"] = line_transform

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]

    await ctrl.validate_config(
        configuration="kitchen.yaml",
        show_secrets=True,
        client=MagicMock(),
        message_id="m-on",
    )

    assert captured["line_transform"] is None


def test_redact_concealed_replaces_wrapped_runs() -> None:
    r"""ESPHome's ``\\x1b[8m...\\x1b[28m`` wrapper resolves to ``<removed>``.

    Spec mirrored from ``esphome.__main__.command_config``: every
    ``(password|key|psk|ssid): VALUE`` line gets the value wrapped
    with the Concealed and Reveal SGR codes. Strip the entire
    wrapped run including the escapes — leaving the literal escape
    bytes in the output would still expose them to anyone screen-
    recording the network tab, even if the visible glyphs were
    hidden by a hypothetical conceal-aware renderer.
    """
    raw = "  password: \x1b[8mhunter2\x1b[28m"
    assert redact_concealed(raw) == "  password: <removed>"


def test_redact_concealed_handles_dashboard_literal_escape() -> None:
    r"""``--dashboard`` mode emits literal ``\\033`` not the raw ESC byte.

    ESPHome's ``--dashboard`` flag re-encodes every real ANSI
    escape as the four-character sequence ``\\033`` so the
    dashboard renderer can re-decode them safely. Validate runs
    always pass ``--dashboard``, so the bytes that hit our handler
    are the literal form, not the raw ESC. The first cut of the
    redactor only matched the raw form and the secret bytes were
    leaking through verbatim — the user saw
    ``ssid: \\033[8mrocketiot\\033[28m`` in the dialog instead
    of ``ssid: <removed>``.
    """
    # Build the literal four-character form by hand to avoid Python
    # interpreting ``\033`` as the octal escape for ESC.
    backslash = "\\"
    literal = f"    - ssid: {backslash}033[8mrocketiot{backslash}033[28m"
    assert redact_concealed(literal) == "    - ssid: <removed>"


def test_redact_concealed_handles_multiple_runs_per_line() -> None:
    """Multiple wrapped runs in one line all get redacted (non-greedy)."""
    raw = "ssid: \x1b[8mwifi-name\x1b[28m psk: \x1b[8msuper-secret\x1b[28m"
    assert redact_concealed(raw) == "ssid: <removed> psk: <removed>"


def test_redact_concealed_leaves_unwrapped_lines_alone() -> None:
    r"""No Concealed wrapper → line is forwarded verbatim.

    Validate output is mostly schema dumps and ANSI colour codes
    that aren't conceal — a too-aggressive replacer would garble
    every line. The pattern is anchored on ``\\x1b[8m...\\x1b[28m``
    so unrelated SGR runs (colours, bold, dim) pass through.
    """
    raw = "INFO Reading configuration kitchen.yaml..."
    assert redact_concealed(raw) == raw

    coloured = "\x1b[32mINFO\x1b[0m starting up"
    assert redact_concealed(coloured) == coloured


# ---------------------------------------------------------------------------
# Slots and the run bound
# ---------------------------------------------------------------------------


def _sleeper(seconds: int) -> list[str]:
    return [sys.executable, "-c", f"import time\nprint('up', flush=True)\ntime.sleep({seconds})\n"]


def _recording_client() -> tuple[WebSocketClient, list[tuple[str, str, Any]]]:
    client = _make_client()
    events: list[tuple[str, str, Any]] = []

    async def capture(mid: str, event: str, data: Any = None) -> None:
        events.append((mid, event, data))

    client.send_event = capture  # type: ignore[method-assign]
    return client, events


async def _wait_for_output(events: list[tuple[str, str, Any]], mid: str) -> None:
    for _ in range(100):
        if any(m == mid and ev == "output" for m, ev, _ in events):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{mid} never produced output")


async def test_stream_subprocess_refuses_when_no_slot_frees_in_time() -> None:
    ctrl = _make_controller()
    client, events = _recording_client()
    slot = asyncio.Semaphore(1)
    holder = asyncio.create_task(ctrl._stream_subprocess(_sleeper(60), client, "s-1", slot=slot))
    await _wait_for_output(events, "s-1")

    with pytest.raises(CommandError) as excinfo:
        await ctrl._stream_subprocess(_sleeper(60), client, "s-2", slot=slot, slot_timeout=0.05)
    assert excinfo.value.code is ErrorCode.UNAVAILABLE

    assert client.cancel_stream("s-1") is True
    await asyncio.gather(holder, return_exceptions=True)
    assert not slot.locked()


async def test_stream_subprocess_waits_for_a_slot_then_runs() -> None:
    ctrl = _make_controller()
    client, events = _recording_client()
    slot = asyncio.Semaphore(1)
    holder = asyncio.create_task(ctrl._stream_subprocess(_sleeper(60), client, "s-1", slot=slot))
    await _wait_for_output(events, "s-1")

    second = [sys.executable, "-c", "print('second')"]
    waiter = asyncio.create_task(
        ctrl._stream_subprocess(second, client, "s-2", slot=slot, slot_timeout=10)
    )
    await asyncio.sleep(0.2)
    assert not waiter.done()
    assert ("s-2", "output", "Waiting for a free slot…") in events

    assert client.cancel_stream("s-1") is True
    await asyncio.gather(holder, return_exceptions=True)
    await asyncio.wait_for(waiter, timeout=10)
    assert ("s-2", "result", {"success": True, "code": 0}) in events


async def test_stop_stream_cancels_a_run_waiting_for_a_slot() -> None:
    ctrl = _make_controller()
    client, events = _recording_client()
    slot = asyncio.Semaphore(1)
    holder = asyncio.create_task(ctrl._stream_subprocess(_sleeper(60), client, "s-1", slot=slot))
    await _wait_for_output(events, "s-1")

    waiter = asyncio.create_task(
        ctrl._stream_subprocess(_sleeper(60), client, "s-2", slot=slot, slot_timeout=30)
    )
    await asyncio.sleep(0.05)
    assert client.cancel_stream("s-2") is True
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert client.cancel_stream("s-1") is True
    await asyncio.gather(holder, return_exceptions=True)
    assert not slot.locked()


async def test_stream_subprocess_idle_bound_stops_a_silent_child_and_frees_the_slot() -> None:
    ctrl = _make_controller()
    client, _events = _recording_client()
    slot = asyncio.Semaphore(1)
    with pytest.raises(CommandError) as excinfo:
        await ctrl._stream_subprocess(_sleeper(60), client, "s-1", slot=slot, idle_timeout=0.3)
    assert excinfo.value.code is ErrorCode.UNAVAILABLE
    assert "No output for" in excinfo.value.message
    assert not slot.locked()


async def test_stream_logs_stays_unbounded(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: dict[str, Any] = {}

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **kwargs: Any) -> None:
        captured.update(kwargs)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]
    await ctrl.stream_logs(configuration="kitchen.yaml", client=MagicMock(), message_id="m")
    assert captured.get("slot") is None
    assert captured.get("idle_timeout") is None


async def test_validate_config_streams_through_the_pool(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    ctrl = _make_controller_with_settings(make_controller, tmp_path, ["esphome"])
    captured: dict[str, Any] = {}

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **kwargs: Any) -> None:
        captured.update(kwargs)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]
    await ctrl.validate_config(
        configuration="kitchen.yaml", show_secrets=False, client=MagicMock(), message_id="m"
    )
    assert captured["slot"] is validate._validate_semaphore
    assert captured["slot_timeout"] == validate._QUEUE_TIMEOUT
    assert captured["idle_timeout"] == ESPHOME_CONFIG_TIMEOUT


async def test_stream_subprocess_lets_a_foreign_timeout_through() -> None:
    ctrl = _make_controller()
    client = _make_client()

    async def slow_send(_mid: str, _event: str, _data: Any = None) -> None:
        raise TimeoutError("socket")

    client.send_event = slow_send  # type: ignore[method-assign]
    with pytest.raises(TimeoutError, match="socket"):
        await asyncio.wait_for(
            ctrl._stream_subprocess(_sleeper(60), client, "s-1", idle_timeout=30), timeout=10
        )


async def test_cancel_during_the_reap_propagates_after_a_swallowed_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctrl = _make_controller()
    client, _events = _recording_client()
    reaped = asyncio.Event()

    class _Proc:
        pid = 4242
        returncode: int | None = None
        stdout = object()

        async def wait(self) -> int:
            await reaped.wait()
            self.returncode = -9
            return -9

    proc = _Proc()

    spawn_kwargs: dict[str, Any] = {}
    killed: list[Any] = []

    async def spawn(*_args: Any, **kwargs: Any) -> _Proc:
        spawn_kwargs.update(kwargs)
        return proc

    async def lines(_stream: Any) -> Any:
        raise asyncio.CancelledError
        yield  # pragma: no cover

    monkeypatch.setattr(
        "esphome_device_builder.controllers.devices.logs.create_subprocess_exec", spawn
    )
    monkeypatch.setattr(
        "esphome_device_builder.controllers.devices.logs.iter_lines_with_progress", lines
    )
    monkeypatch.setattr(
        "esphome_device_builder.controllers.devices.logs.kill_subtree_quietly",
        lambda proc, win_job=None: killed.append(proc),
    )

    closed: list[int] = []
    monkeypatch.setattr(
        logs.WindowsJobObject,
        "create_for_pid",
        lambda pid: SimpleNamespace(terminate=lambda: False, close=lambda: closed.append(pid)),
    )

    task = asyncio.create_task(ctrl._stream_subprocess(["x"], client, "s-1"))
    await asyncio.sleep(0.05)
    assert not task.done()  # the swallowed cancel left the task reaping
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [proc.pid]  # the job handle is released even when the reap is cancelled
    reaped.set()
    await asyncio.sleep(0)
    assert proc.returncode == -9
    # The child owns its session so the cancel kill reaches its subtree.
    assert spawn_kwargs["start_new_session"] is True
    assert killed == [proc]


async def test_idle_bound_resets_while_the_child_keeps_talking() -> None:
    ctrl = _make_controller()
    client, events = _recording_client()
    chatty = [
        sys.executable,
        "-c",
        "import time\nfor _ in range(3):\n    print('tick', flush=True)\n    time.sleep(1.5)\n",
    ]
    await ctrl._stream_subprocess(chatty, client, "s-1", idle_timeout=4.0)
    assert ("s-1", "result", {"success": True, "code": 0}) in events


async def test_stream_wraps_the_child_in_a_windows_job(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[int] = []
    closed: list[int] = []

    class _Job:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def terminate(self) -> bool:
            os.kill(self.pid, signal.SIGTERM)  # TerminateProcess on Windows
            return True

        def close(self) -> None:
            closed.append(self.pid)

    monkeypatch.setattr(
        logs.WindowsJobObject, "create_for_pid", lambda pid: created.append(pid) or _Job(pid)
    )
    ctrl = _make_controller()
    client, events = _recording_client()
    task = asyncio.create_task(ctrl._stream_subprocess(_sleeper(60), client, "s-1"))
    await _wait_for_output(events, "s-1")
    assert client.cancel_stream("s-1") is True
    await asyncio.gather(task, return_exceptions=True)
    assert created and closed == created


async def test_reap_is_bounded_when_the_kill_does_not_take(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ctrl = _make_controller()
    client, events = _recording_client()
    monkeypatch.setattr(logs, "_REAP_TIMEOUT", 0.05)

    class _Proc:
        pid = 4343
        returncode: int | None = None
        stdout = object()

        async def wait(self) -> int:
            await asyncio.sleep(3600)
            return 0

    async def spawn(*_args: Any, **_kwargs: Any) -> _Proc:
        return _Proc()

    async def lines(_stream: Any) -> Any:
        raise asyncio.CancelledError
        yield  # pragma: no cover

    monkeypatch.setattr(
        "esphome_device_builder.controllers.devices.logs.create_subprocess_exec", spawn
    )
    monkeypatch.setattr(
        "esphome_device_builder.controllers.devices.logs.iter_lines_with_progress", lines
    )
    monkeypatch.setattr(
        "esphome_device_builder.controllers.devices.logs.kill_subtree_quietly",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(logs.WindowsJobObject, "create_for_pid", lambda _pid: None)
    slot = asyncio.Semaphore(1)
    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(ctrl._stream_subprocess(["x"], client, "s-1", slot=slot), timeout=5)
    assert "child 4343 did not exit" in caplog.text
    assert not slot.locked()
    assert not any(ev == "result" for _, ev, _ in events)


@pytest.mark.parametrize("command", ["stream_logs", "validate_config"])
async def test_stop_stream_during_path_resolution_cancels_before_spawn(
    tmp_path: Path, make_controller: MakeControllerFactory, command: str
) -> None:
    """A ``devices/stop_stream`` while ``rel_path`` runs in the executor stops the stream.

    The task is registered across that preparatory await, so the stop finds it,
    answers ``cancelled: True``, and the subprocess (and, for validate, its slot)
    is never reached.
    """
    ctrl = make_controller(tmp_path, esphome_cmd=["esphome"])
    entered = threading.Event()
    release = threading.Event()

    def slow_rel_path(configuration: str) -> Path:
        entered.set()
        release.wait(5)
        return Path(configuration)

    ctrl._db.settings.rel_path = slow_rel_path
    spawned: list[list[str]] = []

    async def fake_stream(cmd: list[str], _client: Any, _mid: str, **_kwargs: Any) -> None:
        spawned.append(cmd)

    ctrl._stream_subprocess = fake_stream  # type: ignore[method-assign]
    client = _make_client()
    task = asyncio.create_task(
        getattr(ctrl, command)(configuration="kitchen.yaml", client=client, message_id="s-1")
    )
    try:
        await asyncio.get_running_loop().run_in_executor(None, entered.wait, 5)
        assert await ctrl.stop_stream(stream_id="s-1", client=client) == {"cancelled": True}
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release.set()
    assert spawned == []
    assert client._stream_tasks == {}

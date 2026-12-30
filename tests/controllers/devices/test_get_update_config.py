"""Tests for ``DevicesController.get_config`` / ``update_config``.

These two API commands back the in-browser YAML editor's load and
save flow. The matching upstream handlers in
``esphome/dashboard/web_server.py`` are ``EditRequestHandler.get``
and ``EditRequestHandler.post``; pin our shape against theirs so
HA's editor (and any future esphome-dashboard-api consumer) keeps
working unchanged.

Coverage targets:

* Round-trip: write content with ``update_config`` and re-read it
  with ``get_config``.
* Both methods route the underlying ``Path.read_text`` /
  ``Path.write_text`` through ``loop.run_in_executor`` so the
  blocking syscall doesn't stall the event loop on slow /
  network-mounted config dirs — exercised by asserting the file
  lands on disk after the await returns.
* ``update_config`` triggers a fresh scan + StorageJSON
  regenerate so the dashboard's UI reflects the new YAML without
  waiting for a full compile.
* Path-traversal is gated by ``settings.rel_path`` — already
  covered in ``tests/controllers/test_traversal_validation.py``,
  not duplicated here.
"""

from __future__ import annotations

import asyncio
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from esphome_device_builder.controllers.automations import AutomationsController
from esphome_device_builder.controllers.devices import DevicesController
from esphome_device_builder.controllers.devices import controller as devices_controller
from esphome_device_builder.controllers.devices.helpers import (
    apply_text_edits,
    persist_if_unchanged,
    require_hash_unchanged,
)
from esphome_device_builder.controllers.devices.write_locks import yaml_write_locks
from esphome_device_builder.helpers.api import CommandError
from esphome_device_builder.helpers.text import text_hash
from esphome_device_builder.helpers.uncancellable import quiesce_uncancellable
from esphome_device_builder.models import ErrorCode

from .conftest import MakeControllerFactory


def _stub_regenerate(controller: DevicesController) -> list[str]:
    """Replace ``_schedule_storage_regenerate`` with a list-append closure.

    The production helper is fire-and-forget that internally schedules
    a background task; capturing into a typed ``list[str]`` records
    the call site without dispatching the subprocess. Tests assert on
    the list directly (``regenerated == ["kitchen.yaml"]``) — no
    ``MagicMock`` attribute to misspell on the assertion side, and a
    typo'd reference to the helper name surfaces as ``NameError``.
    """
    regenerated: list[str] = []
    controller._schedule_storage_regenerate = regenerated.append  # type: ignore[method-assign]
    return regenerated


# ---------------------------------------------------------------------------
# get_config
# ---------------------------------------------------------------------------


async def test_get_config_returns_yaml_content(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``get_config`` returns the file's text decoded as UTF-8.

    HA's editor pre-fills the textarea with whatever this returns
    — the dashboard's YAML round-trip starts here. Pin the
    plain-string shape (no JSON envelope) so a refactor that
    wraps the response would surface.
    """
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    yaml_content = "esphome:\n  name: kitchen\n  platform: ESP32\n"
    (tmp_path / "kitchen.yaml").write_text(yaml_content, encoding="utf-8")

    result = await controller.get_config(configuration="kitchen.yaml")

    assert result == yaml_content


async def test_get_config_decodes_utf8_with_unicode(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """UTF-8 content (e.g., comments with non-ASCII) round-trips intact.

    The explicit ``"utf-8"`` arg to ``read_text`` keeps Windows
    safe — the platform default is cp1252 there, which would
    silently mojibake the YAML.
    """
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    yaml_content = "esphome:\n  name: küche\n  # comment with — em dash and ñ\n"
    (tmp_path / "kuche.yaml").write_text(yaml_content, encoding="utf-8")

    result = await controller.get_config(configuration="kuche.yaml")

    assert result == yaml_content


async def test_get_config_missing_file_raises_not_found(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Missing file → ``CommandError(NOT_FOUND)``, not a generic internal error.

    Pin the typed mapping so a defensive refactor that returned ``""``
    instead would surface (the editor would silently load an empty
    buffer for a typo'd configuration), and so the dispatcher no longer
    reports the miss as an opaque ``internal_error``.
    """
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)

    with pytest.raises(CommandError) as excinfo:
        await controller.get_config(configuration="ghost.yaml")
    assert excinfo.value.code == ErrorCode.NOT_FOUND


# ---------------------------------------------------------------------------
# update_config
# ---------------------------------------------------------------------------


async def test_update_config_writes_content_to_disk(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``update_config`` lands the new YAML on disk under the configuration name."""
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    new_content = "esphome:\n  name: kitchen\n  friendly_name: Kitchen\n"

    result = await controller.update_config(configuration="kitchen.yaml", content=new_content)

    assert result is None  # API contract: no payload on success
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == new_content


async def test_rewrite_yaml_saves_the_rewritten_text_and_returns_the_result(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    (tmp_path / "kitchen.yaml").write_text("esphome:\n  name: kitchen\n", encoding="utf-8")

    with patch.object(
        devices_controller, "run_in_executor", wraps=devices_controller.run_in_executor
    ) as spy:
        result = await controller.rewrite_yaml(
            "kitchen.yaml", lambda text: (text + "logger:\n", len(text)), message="Add logger"
        )

    assert spy.await_count == 1
    assert result == len("esphome:\n  name: kitchen\n")
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == (
        "esphome:\n  name: kitchen\nlogger:\n"
    )


async def test_rewrite_yaml_leaves_the_file_alone_when_the_rewrite_raises(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    original = "esphome:\n  name: kitchen\n"
    (tmp_path / "kitchen.yaml").write_text(original, encoding="utf-8")

    def _refuse(_text: str) -> tuple[str, None]:
        raise CommandError(ErrorCode.NOT_FOUND, "nothing to rewrite")

    with (
        patch.object(controller, "_commit_history") as commit,
        pytest.raises(CommandError),
    ):
        await controller.rewrite_yaml("kitchen.yaml", _refuse, message="unused")

    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == original
    commit.assert_not_called()


async def test_rewrite_yaml_does_not_relabel_a_missing_file_inside_the_rewrite(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    (tmp_path / "kitchen.yaml").write_text("esphome:\n  name: kitchen\n", encoding="utf-8")

    def _needs_an_include(_text: str) -> tuple[str, None]:
        raise FileNotFoundError("common.yaml")

    with pytest.raises(FileNotFoundError, match=r"common\.yaml"):
        await controller.rewrite_yaml("kitchen.yaml", _needs_an_include, message="unused")


async def test_automations_delete_with_save_rewrites_the_config_on_disk(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    controller._db.devices = controller
    (tmp_path / "kitchen.yaml").write_text(
        "esphome:\n  name: kitchen\n  on_boot:\n    then:\n      - delay: 1s\n", encoding="utf-8"
    )

    result = await AutomationsController(controller._db).delete(
        configuration="kitchen.yaml",
        location={"kind": "device_on", "trigger": "on_boot"},
        save=True,
    )

    assert result["yaml_diff"] == {"fromLine": 3, "toLine": 5, "replacement": ""}
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == "esphome:\n  name: kitchen\n"


async def test_rewrite_yaml_refuses_to_write_an_empty_config(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    original = "esphome:\n  name: kitchen\n"
    (tmp_path / "kitchen.yaml").write_text(original, encoding="utf-8")

    with pytest.raises(CommandError) as err:
        await controller.rewrite_yaml("kitchen.yaml", lambda text: ("\n", None), message="unused")

    assert err.value.code == ErrorCode.INVALID_ARGS
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == original


async def test_rewrite_yaml_refuses_the_secrets_file(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    (tmp_path / "secrets.yaml").write_text("wifi_password: hunter2\n", encoding="utf-8")

    with pytest.raises(CommandError) as err:
        await controller.rewrite_yaml("secrets.yaml", lambda text: ("", None), message="unused")

    assert err.value.code == ErrorCode.INVALID_ARGS
    assert (tmp_path / "secrets.yaml").read_text(encoding="utf-8") == "wifi_password: hunter2\n"


async def test_rewrite_yaml_of_a_missing_config_is_not_found(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)

    with pytest.raises(CommandError) as err:
        await controller.rewrite_yaml("ghost.yaml", lambda text: (text, None), message="unused")

    assert err.value.code == ErrorCode.NOT_FOUND
    assert not (tmp_path / "ghost.yaml").exists()


def test_every_spelling_of_a_path_shares_one_write_lock(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    lock = controller._yaml_write_lock("kitchen.yaml")
    assert controller._yaml_write_lock("foo/../kitchen.yaml") is lock
    assert controller._yaml_write_lock("./kitchen.yaml") is lock
    assert controller._yaml_write_lock("Kitchen.YAML") is lock
    assert controller._yaml_write_lock("porch.yaml") is not lock


async def test_yaml_write_locks_takes_a_case_variant_pair_once(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)

    async def _hold() -> bool:
        async with yaml_write_locks(controller, ("Kitchen.yaml", "kitchen.yaml")):
            return controller._yaml_write_lock("kitchen.yaml").locked()

    assert await asyncio.wait_for(_hold(), timeout=5) is True


async def test_update_config_is_refused_once_writes_are_quiesced(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    path = tmp_path / "kitchen.yaml"
    path.write_text("a: 1\n", encoding="utf-8")

    await quiesce_uncancellable(timeout=1)

    with pytest.raises(CommandError) as err:
        await controller.update_config(configuration="kitchen.yaml", content="b: 2\n")
    assert err.value.code == ErrorCode.UNAVAILABLE
    assert path.read_text(encoding="utf-8") == "a: 1\n"


async def test_a_cancelled_rewrite_keeps_the_lock_until_its_write_lands(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    path = tmp_path / "kitchen.yaml"
    path.write_text("a: 1\n", encoding="utf-8")
    entered, release = threading.Event(), threading.Event()

    def _slow(_text: str) -> tuple[str, None]:
        entered.set()
        release.wait(5)
        return "a: 2\n", None

    first = asyncio.create_task(controller.rewrite_yaml("kitchen.yaml", _slow, message="first"))
    await asyncio.to_thread(entered.wait, 5)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    second = asyncio.create_task(
        persist_if_unchanged(controller, "kitchen.yaml", "b: 3\n", expected="a: 1\n", message="x")
    )
    await asyncio.sleep(0)
    assert controller._yaml_write_lock("kitchen.yaml").locked()
    release.set()

    with pytest.raises(CommandError) as err:
        await second
    assert err.value.code == ErrorCode.PRECONDITION_FAILED
    assert path.read_text(encoding="utf-8") == "a: 2\n"


async def test_update_config_overwrites_existing_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Writing over an existing YAML replaces it verbatim.

    The editor's "Save" button does this on every keystroke-driven
    save; pin the no-merge / clobber semantics so a refactor that
    accidentally appended would surface.
    """
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    (tmp_path / "kitchen.yaml").write_text("esphome:\n  name: stale\n", encoding="utf-8")
    new_content = "esphome:\n  name: kitchen\n"

    await controller.update_config(configuration="kitchen.yaml", content=new_content)

    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == new_content


async def test_update_config_writes_utf8_unicode_intact(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Non-ASCII content lands on disk as UTF-8.

    Companion to the read test — the explicit ``"utf-8"`` arg
    matters on Windows where the default would otherwise be
    cp1252. Without this, comments with em dashes / accents
    would silently corrupt on save.

    Asserts via ``read_text`` (not ``read_bytes``) because
    ``Path.write_text`` defaults to ``newline=None``, which
    translates LF to CRLF on Windows; the round-trip decode
    normalises newlines so the assertion is platform-independent.
    """
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    new_content = "esphome:\n  name: küche\n  # — and ñ\n"

    await controller.update_config(configuration="kuche.yaml", content=new_content)

    assert (tmp_path / "kuche.yaml").read_text(encoding="utf-8") == new_content


async def test_update_config_triggers_scan(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Each successful write queues a targeted reload on the scanner.

    Save acks on the disk write alone; the reload runs in the
    background via :meth:`DeviceScanner.request` and fires
    DEVICE_UPDATED through the on-change pipeline when the worker
    drains the pending set. Pin the request call so a refactor
    that dropped it would surface — the editor's "save and
    immediately see the device" UX depends on the worker getting
    poked.
    """
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)

    await controller.update_config(configuration="new.yaml", content="esphome:\n  name: new\n")

    assert controller._scanner.calls == [("request", "new.yaml")]


async def test_update_config_schedules_storage_regenerate(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Each successful write schedules a StorageJSON regenerate for that YAML.

    ``_schedule_storage_regenerate`` runs ``esphome compile
    --only-generate`` so ``address`` / ``loaded_integrations`` /
    ``config_hash`` reflect the new YAML without waiting for a
    full build. Mirrors upstream's ``async_schedule_storage_json_update``
    in ``EditRequestHandler``. Pin the call so a refactor that
    skipped the regen for "save" (vs "save and compile") would
    surface — devices showing stale metadata after edits is the
    regression class this prevents.
    """
    controller = make_controller(tmp_path)
    regenerated = _stub_regenerate(controller)

    await controller.update_config(
        configuration="kitchen.yaml", content="esphome:\n  name: kitchen\n"
    )

    assert regenerated == ["kitchen.yaml"]


async def test_update_config_writes_before_requesting_reload(
    tmp_path: Path,
    make_controller: MakeControllerFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``request()`` fires only after the atomic disk write returns.

    Reordering the two would make the scanner's worker pick up
    the stale on-disk bytes and dispatch DEVICE_UPDATED with the
    old metadata. Trace both calls and pin the order so a refactor
    that swapped them would surface.
    """
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: stale\n", encoding="utf-8")
    new_content = "esphome:\n  name: fresh\n"
    order: list[str] = []
    real_write = controller._write_yaml_atomic_async

    async def _trace_write(path: Path, content: str) -> None:
        await real_write(path, content)
        order.append("write")

    def _trace_request(filename: str) -> None:
        order.append(f"request:{filename}")

    monkeypatch.setattr(controller, "_write_yaml_atomic_async", _trace_write)
    monkeypatch.setattr(controller._scanner, "request", _trace_request)

    await controller.update_config(configuration="kitchen.yaml", content=new_content)

    assert order == ["write", "request:kitchen.yaml"]
    assert yaml_path.read_text(encoding="utf-8") == new_content


@pytest.mark.parametrize("content", ["", "  \n\t\n"])
async def test_update_config_refuses_blank_secrets_without_allow_wipe(
    tmp_path: Path, make_controller: MakeControllerFactory, content: str
) -> None:
    """Clearing secrets.yaml without ``allow_wipe`` raises ``INVALID_ARGS``; file untouched."""
    controller = make_controller(tmp_path)
    regenerated = _stub_regenerate(controller)
    target = tmp_path / "secrets.yaml"
    original = "wifi_password: hunter2\n"
    target.write_text(original, encoding="utf-8")

    with pytest.raises(CommandError) as excinfo:
        await controller.update_config(configuration="secrets.yaml", content=content)

    assert excinfo.value.code == ErrorCode.INVALID_ARGS
    assert target.read_text(encoding="utf-8") == original
    assert regenerated == []
    assert controller._scanner.calls == []


async def test_update_config_names_the_matched_secrets_file(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    (tmp_path / "secrets.yml").write_text("wifi_password: hunter2\n", encoding="utf-8")

    with pytest.raises(CommandError) as excinfo:
        await controller.update_config(configuration="secrets.yml", content="")
    assert "from secrets.yml without" in excinfo.value.message

    with pytest.raises(CommandError) as excinfo:
        await controller.update_config(configuration="secrets.yml", content="- not\n- a mapping\n")
    assert "invalid secrets.yml: secrets.yml must be a top-level mapping" in excinfo.value.message


@pytest.mark.parametrize("content", ["", "   \n\n"])
async def test_update_config_wipes_secrets_with_allow_wipe(
    tmp_path: Path, make_controller: MakeControllerFactory, content: str
) -> None:
    """``allow_wipe=True`` clears secrets.yaml (the confirmed destructive save)."""
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    target = tmp_path / "secrets.yaml"
    target.write_text("wifi_password: hunter2\n", encoding="utf-8")

    await controller.update_config(configuration="secrets.yaml", content=content, allow_wipe=True)

    assert target.read_text(encoding="utf-8") == content


async def test_update_config_refuses_empty_device_yaml_even_with_allow_wipe(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """``allow_wipe`` is secrets-scoped; an empty device YAML is still refused."""
    controller = make_controller(tmp_path)
    regenerated = _stub_regenerate(controller)
    target = tmp_path / "kitchen.yaml"
    original = "esphome:\n  name: kitchen\n"
    target.write_text(original, encoding="utf-8")

    with pytest.raises(CommandError) as excinfo:
        await controller.update_config(configuration="kitchen.yaml", content="", allow_wipe=True)

    assert excinfo.value.code == ErrorCode.INVALID_ARGS
    assert "delete action" in excinfo.value.message
    assert target.read_text(encoding="utf-8") == original
    assert regenerated == []
    assert controller._scanner.calls == []


async def test_update_config_with_expected_writes_while_the_text_still_matches(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    regenerated = _stub_regenerate(controller)
    (tmp_path / "kitchen.yaml").write_text("esphome:\n  name: kitchen\n", encoding="utf-8")

    await controller.update_config(
        configuration="kitchen.yaml",
        content="esphome:\n  name: kitchen\n  friendly_name: Kitchen\n",
        expected="esphome:\n  name: kitchen\n",
    )

    assert "friendly_name" in (tmp_path / "kitchen.yaml").read_text(encoding="utf-8")
    assert regenerated == ["kitchen.yaml"]
    assert controller._scanner.calls == [("request", "kitchen.yaml")]


async def test_update_config_with_expected_refuses_a_file_that_moved_on(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    regenerated = _stub_regenerate(controller)
    (tmp_path / "kitchen.yaml").write_text("esphome:\n  name: kitchen\n", encoding="utf-8")

    with pytest.raises(CommandError) as excinfo:
        await controller.update_config(
            configuration="kitchen.yaml", content="esphome:\n  name: k2\n", expected="stale\n"
        )

    assert excinfo.value.code is ErrorCode.PRECONDITION_FAILED
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == "esphome:\n  name: kitchen\n"
    assert regenerated == []
    assert controller._scanner.calls == []


@pytest.mark.parametrize(
    ("configuration", "expected", "fragment"),
    [
        ("secrets.yaml", "a: 1\n", "not supported for secrets.yaml"),
        ("kitchen.yaml", 7, "expected must be a string"),
    ],
)
async def test_update_config_refuses_expected_where_it_cannot_apply(
    tmp_path: Path,
    make_controller: MakeControllerFactory,
    configuration: str,
    expected: object,
    fragment: str,
) -> None:
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)

    with pytest.raises(CommandError) as excinfo:
        await controller.update_config(
            configuration=configuration,
            content="a: 1\n",
            expected=expected,  # type: ignore[arg-type]
        )

    assert excinfo.value.code is ErrorCode.INVALID_ARGS
    assert fragment in excinfo.value.message


async def test_update_config_rejects_non_bool_allow_wipe(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """A non-boolean ``allow_wipe`` is rejected with ``INVALID_ARGS``."""
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)

    with pytest.raises(CommandError) as excinfo:
        await controller.update_config(
            configuration="secrets.yaml",
            content="",
            allow_wipe="yes",  # type: ignore[arg-type]
        )

    assert excinfo.value.code == ErrorCode.INVALID_ARGS
    assert "allow_wipe" in excinfo.value.message


async def test_update_config_writes_valid_secrets_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """A valid whole-file secrets.yaml save lands on disk (via the shared lock branch)."""
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    content = "wifi_ssid: home\nwifi_password: hunter2\n"

    result = await controller.update_config(configuration="secrets.yaml", content=content)

    assert result is None
    assert (tmp_path / "secrets.yaml").read_text(encoding="utf-8") == content


async def test_a_cancelled_secrets_save_keeps_the_secrets_lock_until_it_lands(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    release = asyncio.Event()
    real_write = controller._write_yaml_atomic_async

    async def _slow_write(path: Path, content: str) -> None:
        await release.wait()
        await real_write(path, content)

    controller._write_yaml_atomic_async = _slow_write  # type: ignore[method-assign]
    content = "wifi_ssid: home\nwifi_password: hunter2\n"
    caller = asyncio.create_task(
        controller.update_config(configuration="secrets.yaml", content=content)
    )
    for _ in range(50):
        if controller._db.secrets_write_lock.locked():
            break
        await asyncio.sleep(0.01)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert controller._db.secrets_write_lock.locked()
    release.set()

    async with asyncio.timeout(5), controller._db.secrets_write_lock:
        assert (tmp_path / "secrets.yaml").read_text(encoding="utf-8") == content


async def test_update_config_rejects_invalid_secrets_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """A malformed ``secrets.yaml`` is rejected and the prior good file survives."""
    controller = make_controller(tmp_path)
    regenerated = _stub_regenerate(controller)
    target = tmp_path / "secrets.yaml"
    original = "wifi_ssid: home\nwifi_password: hunter2\n"
    target.write_text(original, encoding="utf-8")
    bad = 'wifi_ssid: "myssid"\nwifi_password: "mypassword"\nxx:xxx\na:a\n'

    with pytest.raises(CommandError) as excinfo:
        await controller.update_config(configuration="secrets.yaml", content=bad)

    assert excinfo.value.code == ErrorCode.INVALID_ARGS
    assert "line" in excinfo.value.message
    assert target.read_text(encoding="utf-8") == original
    assert regenerated == []
    assert controller._scanner.calls == []


async def test_update_config_rejects_non_mapping_secrets_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """A ``secrets.yaml`` whose top level is a list/scalar is rejected."""
    controller = make_controller(tmp_path)
    regenerated = _stub_regenerate(controller)
    target = tmp_path / "secrets.yaml"
    original = "wifi_ssid: home\n"
    target.write_text(original, encoding="utf-8")

    with pytest.raises(CommandError) as excinfo:
        await controller.update_config(configuration="secrets.yaml", content="- a\n- b\n")

    assert excinfo.value.code == ErrorCode.INVALID_ARGS
    assert "mapping" in excinfo.value.message
    assert target.read_text(encoding="utf-8") == original
    assert regenerated == []


async def test_update_config_accepts_valid_secrets_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """A well-formed ``secrets.yaml`` mapping writes through unchanged."""
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    content = "wifi_ssid: home\nwifi_password: hunter2\n"

    await controller.update_config(configuration="secrets.yaml", content=content)

    assert (tmp_path / "secrets.yaml").read_text(encoding="utf-8") == content


@pytest.mark.skipif(sys.platform == "win32", reason="Windows doesn't honor POSIX mode bits")
async def test_update_config_secrets_save_preserves_operator_mode(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """A whole-file secrets.yaml save keeps an operator-tightened mode."""
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    target = tmp_path / "secrets.yaml"
    target.write_text("wifi_ssid: home\n", encoding="utf-8")
    target.chmod(0o600)

    await controller.update_config(configuration="secrets.yaml", content="wifi_ssid: new\n")

    assert target.read_text(encoding="utf-8") == "wifi_ssid: new\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


async def test_update_config_accepts_comment_only_secrets_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """A comment-only ``secrets.yaml`` (parses to ``None``) is a legitimate file."""
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    content = "# add your secrets below\n"

    await controller.update_config(configuration="secrets.yaml", content=content)

    assert (tmp_path / "secrets.yaml").read_text(encoding="utf-8") == content


async def test_update_config_does_not_validate_device_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Device YAML with ``!secret`` tags (not plain-safe-loadable) still writes.

    The parse guard is scoped to ``secrets.yaml``; device configs carry
    ESPHome tags a safe loader rejects and must land so the user can
    repair them in the editor.
    """
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    content = "wifi:\n  ssid: !secret wifi_ssid\n  password: !secret wifi_password\n"

    await controller.update_config(configuration="kitchen.yaml", content=content)

    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == content


async def test_round_trip_update_then_get_returns_written_content(
    tmp_path: Path,
    make_controller: MakeControllerFactory,
) -> None:
    """End-to-end: ``update_config`` then ``get_config`` returns what was written.

    Higher-level confidence that the two halves of the editor's
    save / reload cycle line up against the same file at the same
    path. A future refactor that used different paths in
    ``rel_path`` for read vs write would surface here.
    """
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    written = "esphome:\n  name: roundtrip\n"

    await controller.update_config(configuration="rt.yaml", content=written)
    read_back = await controller.get_config(configuration="rt.yaml")

    assert read_back == written


async def test_rewrite_yaml_with_text_edits_saves_through_the_real_controller(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    regenerated = _stub_regenerate(controller)
    (tmp_path / "kitchen.yaml").write_text("esphome:\n  name: kitchen\n", encoding="utf-8")

    def _rewrite(current: str) -> tuple[str, None]:
        edits = [{"old_text": "name: kitchen", "new_text": "name: k2"}]
        return apply_text_edits(current, edits, "kitchen.yaml"), None

    await controller.rewrite_yaml("kitchen.yaml", _rewrite, message="Edit kitchen.yaml")

    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == "esphome:\n  name: k2\n"
    assert regenerated == ["kitchen.yaml"]


def test_text_edits_stop_looking_after_the_second_match() -> None:
    class CountingText(str):
        __slots__ = ()
        finds = 0

        def find(self, sub: str, start: int = 0) -> int:  # type: ignore[override]
            CountingText.finds += 1
            return super().find(sub, start)

    with pytest.raises(CommandError, match="occurs 2 or more times"):
        apply_text_edits(CountingText("aaaa"), [{"old_text": "a", "new_text": "b"}], "k.yaml")

    assert CountingText.finds == 2


@pytest.mark.parametrize("line_end", ["\r\n", "\r"])
async def test_text_edit_hash_stays_valid_after_inserting_other_line_endings(
    tmp_path: Path, make_controller: MakeControllerFactory, line_end: str
) -> None:
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    (tmp_path / "kitchen.yaml").write_text("a: 1\n", encoding="utf-8")

    def _insert(current: str) -> tuple[str, str]:
        edits = [{"old_text": "a: 1", "new_text": f"a: 2{line_end}b: 3"}]
        new_text = apply_text_edits(current, edits, "kitchen.yaml")
        return new_text, text_hash(new_text)

    saved_hash = await controller.rewrite_yaml("kitchen.yaml", _insert, message="Edit")

    def _guarded(current: str) -> tuple[str, None]:
        require_hash_unchanged(current, saved_hash, "kitchen.yaml")
        return apply_text_edits(current, [{"old_text": "b: 3", "new_text": "c: 4"}], ""), None

    await controller.rewrite_yaml("kitchen.yaml", _guarded, message="Edit")

    assert await controller.get_config(configuration="kitchen.yaml") == "a: 2\nc: 4\n"


async def test_update_config_fills_an_empty_file_read_through_the_real_controller(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    (tmp_path / "kitchen.yaml").write_text("", encoding="utf-8")

    expected = await controller.get_config(configuration="kitchen.yaml")
    await controller.update_config(
        configuration="kitchen.yaml", content="esphome:\n", expected=expected
    )

    assert expected == ""
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == "esphome:\n"


async def test_rewrite_yaml_refuses_text_edits_that_empty_the_file(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    regenerated = _stub_regenerate(controller)
    (tmp_path / "kitchen.yaml").write_text("esphome:\n", encoding="utf-8")

    def _rewrite(current: str) -> tuple[str, None]:
        edits = [{"old_text": "esphome:", "new_text": ""}]
        return apply_text_edits(current, edits, "kitchen.yaml"), None

    with pytest.raises(CommandError) as exc_info:
        await controller.rewrite_yaml("kitchen.yaml", _rewrite, message="Edit kitchen.yaml")

    assert exc_info.value.code == ErrorCode.INVALID_ARGS
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == "esphome:\n"
    assert regenerated == []


def _slow_hash_check(current: str, expected_hash: str, configuration: str) -> None:
    """Check the hash, then hold the file long enough for an unlocked rival to read it too."""
    require_hash_unchanged(current, expected_hash, configuration)
    time.sleep(0.05)


async def _save_whole_file(controller: DevicesController, content: str, read_hash: str) -> None:
    await persist_if_unchanged(
        controller,
        "kitchen.yaml",
        content,
        expected=read_hash,
        require=_slow_hash_check,
        message="Edit kitchen.yaml",
    )


async def _save_edit(controller: DevicesController, content: str, read_hash: str) -> None:
    def _rewrite(current: str) -> tuple[str, None]:
        _slow_hash_check(current, read_hash, "kitchen.yaml")
        edits = [{"old_text": "a: 1", "new_text": content.rstrip("\n")}]
        return apply_text_edits(current, edits, "kitchen.yaml"), None

    await controller.rewrite_yaml("kitchen.yaml", _rewrite, message="Edit kitchen.yaml")


@pytest.mark.parametrize("save", [_save_whole_file, _save_edit])
async def test_two_writes_from_the_same_read_cannot_both_land(
    tmp_path: Path, make_controller: MakeControllerFactory, save: Any
) -> None:
    controller = make_controller(tmp_path)
    _stub_regenerate(controller)
    (tmp_path / "kitchen.yaml").write_text("a: 1\n", encoding="utf-8")
    read_hash = text_hash(await controller.get_config(configuration="kitchen.yaml"))

    results = await asyncio.gather(
        save(controller, "b: 2\n", read_hash),
        save(controller, "c: 3\n", read_hash),
        return_exceptions=True,
    )

    refused = [r for r in results if isinstance(r, CommandError)]
    assert len(refused) == 1
    assert refused[0].code is ErrorCode.PRECONDITION_FAILED
    winner = "b: 2\n" if results[0] is None else "c: 3\n"
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == winner


async def test_secrets_editor_reads_and_saves_the_secrets_file_env(
    tmp_path: Path, make_controller: MakeControllerFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``secrets.yaml`` in the editor is ``$ESPHOME_SECRETS_FILE``, even outside the config dir."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "secrets.yaml").write_text("wifi_password: config_dir\n", encoding="utf-8")
    override = tmp_path / "private" / "esphome.yaml"
    override.parent.mkdir()
    override.write_text("wifi_password: from_env\n", encoding="utf-8")
    override.chmod(0o600)
    monkeypatch.setenv("ESPHOME_SECRETS_FILE", str(override))
    controller = make_controller(config_dir)
    _stub_regenerate(controller)

    assert await controller.get_config(configuration="secrets.yaml") == "wifi_password: from_env\n"
    content = "wifi_ssid: home\nwifi_password: hunter2\n"
    await controller.update_config(configuration="secrets.yaml", content=content)

    assert override.read_text(encoding="utf-8") == content
    if sys.platform != "win32":
        assert stat.S_IMODE(override.stat().st_mode) == 0o600
    # The atomic save stages beside the target, so nothing lands in the config dir.
    assert sorted(p.name for p in config_dir.iterdir()) == ["secrets.yaml"]
    assert sorted(p.name for p in override.parent.iterdir()) == ["esphome.yaml"]
    untouched = (config_dir / "secrets.yaml").read_text(encoding="utf-8")
    assert untouched == "wifi_password: config_dir\n"

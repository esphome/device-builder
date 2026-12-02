"""Devices under ``devices/``: unique file names, the build state they key, other spellings."""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from esphome_device_builder.controllers._device_scanner import DeviceScanner
from esphome_device_builder.controllers.version_history import VersionHistoryController
from esphome_device_builder.helpers.api import CommandError
from esphome_device_builder.helpers.event_bus import EventBus
from esphome_device_builder.helpers.storage_path import resolve_storage_path
from esphome_device_builder.helpers.validated_config_cache import json_cache_path
from esphome_device_builder.models import ErrorCode, UserPreferences
from tests._storage_fixtures import write_storage_json

from .conftest import DESK, PLUG_LAMP, SWITCH_LAMP, TREE, Changes, Setup, write_tree

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges")

DESK_TAKEN = f"A device named desk.yaml already exists ({DESK}); device file names must be unique"


def _sidecar(configuration: str) -> Path:
    """Write the file-name keyed StorageJSON of *configuration* and return its path. Blocking."""
    path = resolve_storage_path(configuration)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    return path


def _validated_cache(configuration: str) -> Path:
    """Write the file-name keyed validated-config cache of *configuration*. Blocking."""
    path = json_cache_path(configuration)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")
    return path


def _storage_json(tmp_path: Path, configuration: str, name: str) -> Path:
    """Write a loadable StorageJSON of *configuration* where esphome reads it. Blocking."""
    data_dir = resolve_storage_path(configuration).parent.parent
    return write_storage_json(tmp_path, configuration, overrides={"name": name}, data_dir=data_dir)


async def _refused(call: object) -> str:
    """Await *call*, which must raise ``INVALID_ARGS``; return its message."""
    with pytest.raises(CommandError) as exc_info:
        await call  # type: ignore[misc]
    assert exc_info.value.code is ErrorCode.INVALID_ARGS
    return str(exc_info.value)


@pytest.mark.parametrize("overwrite", [False, True])
async def test_creating_a_device_named_like_a_nested_one_is_refused(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes], overwrite: bool
) -> None:
    (_, devices, _), _, _ = repo

    call = devices.create_device(name="desk", file_content="logger:\n", overwrite=overwrite)

    assert await _refused(call) == DESK_TAKEN
    assert not (tmp_path / "desk.yaml").exists()


async def test_cloning_onto_a_nested_device_name_is_refused(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    (_, devices, _), _, _ = repo

    call = devices.clone_device(configuration="kitchen.yaml", new_name="desk")

    assert await _refused(call) == DESK_TAKEN
    assert not (tmp_path / "desk.yaml").exists()


async def test_adopting_a_device_named_like_a_nested_one_is_refused(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    (_, devices, _), _, _ = repo
    devices.state.import_result = {}

    call = devices.import_device(
        name="desk",
        project_name="acme.desk",
        package_import_url="github://acme/desk.yaml@main",
        friendly_name=None,
        encryption=None,
    )

    assert await _refused(call) == DESK_TAKEN
    assert not (tmp_path / "desk.yaml").exists()


def _bundle(config_filename: str, text: str) -> bytes:
    """Build a one-file ``esphome bundle`` archive holding *config_filename*."""
    manifest = {
        "manifest_version": 1,
        "esphome_version": "2026.6.0",
        "config_filename": config_filename,
        "files": [config_filename],
        "has_secrets": False,
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in (("manifest.json", json.dumps(manifest)), (config_filename, text)):
            info = tarfile.TarInfo(name)
            info.size = len(data.encode())
            tar.addfile(info, io.BytesIO(data.encode()))
    return buf.getvalue()


async def test_importing_a_bundle_named_like_a_nested_device_is_refused(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    (_, devices, _), _, _ = repo

    call = devices.import_bundle(bundle_bytes=_bundle("desk.yaml", "esphome:\n  name: desk\n"))

    assert await _refused(call) == DESK_TAKEN
    assert not (tmp_path / "desk.yaml").exists()


@pytest.mark.parametrize("config_only", [False, True])
async def test_renaming_onto_a_nested_device_name_is_refused(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes], config_only: bool
) -> None:
    (_, devices, _), _, _ = repo

    call = devices.rename_device(
        configuration="kitchen.yaml", new_name="desk", config_only=config_only
    )

    assert await _refused(call) == DESK_TAKEN
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == TREE["kitchen.yaml"]
    assert not (tmp_path / "desk.yaml").exists()


@pytest.mark.parametrize(
    "configuration",
    [
        "./devices/lights/desk.yaml",
        "common/../devices/lights/desk.yaml",
        "devices//lights/desk.yaml",
        "devices/lights/./desk.yaml",
        "DEVICES/lights/desk.yaml",
        # Absolute: the test's config dir is prepended.
        "/devices/lights/desk.yaml",
    ],
)
async def test_other_spellings_of_a_nested_device_are_refused_archive_and_rename(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes], configuration: str
) -> None:
    (_, devices, _), _, _ = repo
    if configuration.startswith("/"):
        configuration = f"{tmp_path.as_posix()}{configuration}"

    renamed = devices.rename_device(configuration=configuration, new_name="desk2", config_only=True)
    assert "Renaming is not supported yet" in await _refused(renamed)
    assert "Archiving is not supported yet" in await _refused(
        devices.archive_device(configuration=configuration)
    )

    assert (tmp_path / DESK).read_text(encoding="utf-8") == TREE[DESK]
    assert not (tmp_path / "desk2.yaml").exists()
    assert not (tmp_path / "archive" / "desk.yaml").exists()


@posix_only
async def test_a_folder_symlink_onto_a_nested_device_is_refused_archive(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    """The firmware rename twin is in test_nested_devices (devices/rename resolves on the loop)."""
    (_, devices, _), _, _ = repo
    (tmp_path / "lights").symlink_to("devices/lights", target_is_directory=True)

    archived = devices.archive_device(configuration="lights/desk.yaml")
    assert "Archiving is not supported yet" in await _refused(archived)

    assert (tmp_path / DESK).read_text(encoding="utf-8") == TREE[DESK]
    assert not (tmp_path / "archive" / "desk.yaml").exists()


@pytest.mark.parametrize(("configuration", "message"), [(None, "empty"), ("", "empty")])
async def test_archiving_without_a_configuration_is_invalid_args(
    repo: tuple[Setup, DeviceScanner, Changes], configuration: str | None, message: str
) -> None:
    (_, devices, _), _, _ = repo

    assert message in await _refused(devices.archive_device(configuration=configuration))


@pytest.mark.parametrize("new_name", ["devices/lights/pantry", "devices\\lights\\pantry", "a/b"])
async def test_a_new_name_carrying_a_path_is_refused(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes], new_name: str
) -> None:
    (_, devices, _), _, _ = repo
    expected = f"new_name must be a device name, not a path: {new_name!r}"

    assert (
        await _refused(devices.clone_device(configuration="kitchen.yaml", new_name=new_name))
        == expected
    )
    for config_only in (False, True):
        renamed = devices.rename_device(
            configuration="kitchen.yaml", new_name=new_name, config_only=config_only
        )
        assert await _refused(renamed) == expected

    assert not (tmp_path / "devices/lights/pantry.yaml").exists()
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == TREE["kitchen.yaml"]


@pytest.mark.parametrize(
    "configuration", ["desk.yaml", "./desk.yaml", "devices/other/kitchen.yaml"]
)
async def test_saving_a_new_device_file_named_like_another_device_is_refused(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes], configuration: str
) -> None:
    (_, devices, commits), _, _ = repo

    saved = devices.update_config(configuration=configuration, content="logger:\n")
    message = await _refused(saved)

    assert "device file names must be unique" in message
    assert not (tmp_path / configuration).exists()
    assert commits == []


async def test_saving_existing_files_and_new_unique_devices_still_works(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    """Only creating a name twin is refused; an existing device or secrets.yaml saves as before."""
    (_, devices, _), _, _ = repo

    await devices.update_config(configuration=DESK, content="logger:\n")
    await devices.update_config(configuration="secrets.yaml", content="wifi_ssid: x\n")
    await devices.update_config(configuration="pantry.yaml", content="logger:\n")

    assert (tmp_path / DESK).read_text(encoding="utf-8") == "logger:\n"
    assert (tmp_path / "pantry.yaml").read_text(encoding="utf-8") == "logger:\n"


async def test_restoring_a_deleted_top_level_twin_of_a_nested_device_is_refused(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    """Version history can't bring back ``desk.yaml`` while ``devices/lights/desk.yaml`` exists."""
    (_, devices, _), _, _ = repo
    prefs = UserPreferences(version_history_enabled=True)
    history = VersionHistoryController(
        SimpleNamespace(  # type: ignore[arg-type]
            bus=EventBus(),
            devices=devices,
            settings=devices._db.settings,
            config=SimpleNamespace(prefs=SimpleNamespace(snapshot=lambda: prefs)),
        )
    )
    await history.start()
    twin = tmp_path / "desk.yaml"
    twin.write_text("esphome:\n  name: old-desk\n", encoding="utf-8")
    sha = await history.record_configuration("desk.yaml", "Create desk.yaml")
    twin.unlink()
    await history.record_configuration("desk.yaml", "Delete desk.yaml")

    message = await _refused(history.restore(configuration="desk.yaml", sha=sha))

    assert message == DESK_TAKEN
    assert not twin.exists()


async def test_deleting_a_device_spelled_otherwise_wipes_its_own_build_state(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    """An absolute spelling is the device itself, not a second file sharing its name."""
    (_, devices, _), scanner, _ = repo
    sidecar = await asyncio.to_thread(_sidecar, "kitchen.yaml")
    await scanner.scan()

    await devices.delete_device(configuration=str(tmp_path / "kitchen.yaml"))

    assert not (tmp_path / "kitchen.yaml").exists()
    assert not sidecar.exists()


async def test_archiving_a_path_outside_the_config_dir_is_refused_as_before(
    repo: tuple[Setup, DeviceScanner, Changes],
) -> None:
    (_, devices, _), _, _ = repo

    message = await _refused(devices.archive_device(configuration="../devices/x/desk.yaml"))

    assert "plain filename" in message


async def test_renaming_a_top_level_device_spelled_otherwise_still_works(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    """Only a spelling that reaches a nested device is refused; a top-level alias is as before."""
    (_, devices, _), _, _ = repo

    await devices.rename_device(
        configuration="common/../kitchen.yaml", new_name="pantry", config_only=True
    )

    assert (tmp_path / "pantry.yaml").is_file()
    assert not (tmp_path / "kitchen.yaml").exists()


def _regens(devices: object, scanner: DeviceScanner, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Route the scanner's changes through the real handler; return the regens it schedules."""
    scheduled: list[str] = []
    monkeypatch.setattr(devices, "_schedule_storage_regenerate", scheduled.append)
    # The mDNS / reachability side of the handler, which a bare controller doesn't start.
    for name in ("_state_monitor", "_reachability"):
        monkeypatch.setattr(devices, name, MagicMock(), raising=False)
    scanner._on_change = devices._on_scan_change  # type: ignore[attr-defined]
    return scheduled


async def _assert_survivor_regenerates(
    scanner: DeviceScanner, scheduled: list[str], survivor: str
) -> None:
    """*survivor* loads with no build state of its own and is queued to regenerate it."""
    device = scanner.get_by_configuration(survivor)
    assert device is not None
    assert (device.load_error, device.name_shared_with) == ("", ())
    assert device.loaded_integrations == []
    assert scheduled == [survivor]


async def test_deleting_one_of_two_devices_sharing_a_name_drops_the_build_state(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whose the shared StorageJSON is can't be told, so the survivor must not inherit it."""
    (_, devices, _), scanner, _ = repo
    await scanner.scan()
    sidecar = await asyncio.to_thread(_storage_json, tmp_path, "lamp.yaml", "switch-lamp")
    cache = await asyncio.to_thread(_validated_cache, "lamp.yaml")
    scheduled = _regens(devices, scanner, monkeypatch)

    await devices.delete_device(configuration=SWITCH_LAMP)

    assert not (tmp_path / SWITCH_LAMP).exists()
    assert not sidecar.exists()
    assert not cache.exists()
    await _assert_survivor_regenerates(scanner, scheduled, PLUG_LAMP)


async def test_archiving_a_device_whose_name_a_nested_one_shares(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archive drops the shared build state, unarchive refuses, delete leaves the twin's."""
    (_, devices, _), scanner, _ = repo
    twin = "devices/other/kitchen.yaml"
    write_tree(tmp_path, {twin: "esphome:\n  name: kitchen2\n"})
    await scanner.scan()
    sidecar = await asyncio.to_thread(_storage_json, tmp_path, "kitchen.yaml", "kitchen")
    cache = await asyncio.to_thread(_validated_cache, "kitchen.yaml")
    scheduled = _regens(devices, scanner, monkeypatch)

    await devices.archive_device(configuration="kitchen.yaml")

    assert (tmp_path / "archive" / "kitchen.yaml").is_file()
    assert not sidecar.exists()
    assert not cache.exists()
    await _assert_survivor_regenerates(scanner, scheduled, twin)

    message = await _refused(devices.unarchive_device(configuration="kitchen.yaml"))
    assert message.startswith("A device named kitchen.yaml already exists (devices/other/")
    assert not (tmp_path / "kitchen.yaml").exists()

    # The twin's own regenerated state, from after the archive, is left to it.
    regenerated = await asyncio.to_thread(_sidecar, "kitchen.yaml")
    devices._metadata_store.set_field("kitchen.yaml", "labels", ["archived"])
    await devices.delete_archived(configuration="kitchen.yaml")

    assert not (tmp_path / "archive" / "kitchen.yaml").exists()
    assert regenerated.is_file()
    # The archived device's path-keyed metadata goes; the twin's is under its own path.
    assert devices._metadata_store.get("kitchen.yaml") == {}


@pytest.mark.parametrize("shared", [False, True])
async def test_config_only_rename_drops_a_shared_storage_json(
    tmp_path: Path,
    repo: tuple[Setup, DeviceScanner, Changes],
    monkeypatch: pytest.MonkeyPatch,
    shared: bool,
) -> None:
    """Renaming ``lamp.yaml`` while a nested ``lamp.yaml`` exists hands its state to neither."""
    (_, devices, _), scanner, _ = repo
    write_tree(tmp_path, {"lamp.yaml": "esphome:\n  name: lamp\n"})
    # Only PLUG_LAMP is left to share the name, so the rename resolves the clash.
    (tmp_path / SWITCH_LAMP).unlink()
    if not shared:
        (tmp_path / PLUG_LAMP).unlink()
    await scanner.scan()
    sidecar = await asyncio.to_thread(_storage_json, tmp_path, "lamp.yaml", "lamp")
    cache = await asyncio.to_thread(_validated_cache, "lamp.yaml")
    storage_dir = sidecar.parent
    scheduled = _regens(devices, scanner, monkeypatch)

    result = await devices.rename_device(
        configuration="lamp.yaml", new_name="porch", config_only=True
    )

    assert result == {"configuration": "porch.yaml", "job": None}
    assert (tmp_path / "porch.yaml").is_file()
    assert not (tmp_path / "lamp.yaml").exists()
    assert not sidecar.exists()
    moved = storage_dir / "porch.yaml.json"
    if shared:
        # Neither the renamed device nor the twin inherits it; both regenerate their own.
        assert not moved.exists()
        assert not cache.exists()
        await _assert_survivor_regenerates(
            scanner, [s for s in scheduled if s != "porch.yaml"], PLUG_LAMP
        )
        assert "porch.yaml" in scheduled
    else:
        assert json.loads(moved.read_text(encoding="utf-8"))["name"] == "porch"
        assert cache.is_file()


async def test_cloning_a_nested_device_is_refused(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    """The copy would land at the top level, where ``!include ../../common/...`` breaks."""
    (_, devices, _), _, _ = repo

    message = await _refused(devices.clone_device(configuration=DESK, new_name="desk2"))

    assert message == (
        f"Cloning is not supported yet for a device inside the devices/ folder ({DESK})"
    )
    assert not (tmp_path / "desk2.yaml").exists()
    assert (tmp_path / DESK).read_text(encoding="utf-8") == TREE[DESK]


async def test_restoring_a_nested_device_whose_folder_was_deleted(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    """Version history recreates ``devices/porch/`` along with the restored device."""
    (_, devices, _), _, _ = repo
    prefs = UserPreferences(version_history_enabled=True)
    history = VersionHistoryController(
        SimpleNamespace(  # type: ignore[arg-type]
            bus=EventBus(),
            devices=devices,
            settings=devices._db.settings,
            config=SimpleNamespace(prefs=SimpleNamespace(snapshot=lambda: prefs)),
        )
    )
    await history.start()
    porch = "devices/porch/front/porch.yaml"
    write_tree(tmp_path, {porch: "esphome:\n  name: porch\n"})
    sha = await history.record_configuration(porch, f"Create {porch}")
    await asyncio.to_thread(shutil.rmtree, tmp_path / "devices" / "porch")
    await history.record_configuration(porch, f"Delete {porch}")

    result = await history.restore(configuration=porch, sha=sha)

    assert result["configuration"] == porch
    assert (tmp_path / porch).read_text(encoding="utf-8") == "esphome:\n  name: porch\n"


async def test_restoring_outside_the_config_dir_creates_no_folder(
    tmp_path: Path, repo: tuple[Setup, DeviceScanner, Changes]
) -> None:
    """The folder is only made once ``rel_path`` has confined the path to the config dir."""
    (_, devices, _), _, _ = repo
    outside = tmp_path.parent / f"{tmp_path.name}-outside"

    restored = devices.apply_restored_yaml(
        f"../{outside.name}/x/desk9.yaml", "logger:\n", restored_from="abc1234"
    )

    assert "Invalid configuration filename" in await _refused(restored)
    assert not outside.exists()

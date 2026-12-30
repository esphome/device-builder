"""E2E: edits saved during and after an OTA rename end up in the renamed device."""

from __future__ import annotations

import sys
import zlib
from pathlib import Path

import pytest

from esphome_device_builder.controllers.devices import controller as devices_controller
from esphome_device_builder.controllers.firmware import controller as firmware_controller
from esphome_device_builder.helpers.device_yaml import parse_esphome_meta
from esphome_device_builder.models import JobType

from ..conftest import MakeSettingsFactory, wait_until
from .conftest import completed_job, single_device_dashboard

_YAML = "esphome:\n  name: kitchen\n  friendly_name: Kitchen\n"

# Builds like esphome, with a hash of the YAML text; an upload runs until ``flashed`` exists.
_FAKE_ESPHOME = """\
import sys, time, zlib
from pathlib import Path
sys.path.insert(0, {repo!r})
from tests._storage_fixtures import write_build_info, write_storage_json
yaml = next(Path(arg) for arg in sys.argv if arg.endswith(".yaml"))
if "upload" in sys.argv:
    (yaml.parent / "flashing").touch()
    while not (yaml.parent / "flashed").exists():
        time.sleep(0.01)
else:
    build = yaml.parent / ".esphome" / "build" / yaml.stem
    write_build_info(build, config_hash=zlib.crc32(yaml.read_bytes()))
    loaded = {{"loaded_integrations": ["api"]}}
    write_storage_json(yaml.parent, yaml.name, build_path=build, overrides=loaded)
"""


def _config_hash(yaml_path: Path) -> str:
    return f"{zlib.crc32(yaml_path.read_bytes()):08x}"


async def test_edits_saved_during_and_after_a_rename_reach_the_renamed_device(
    make_settings: MakeSettingsFactory,
    _hermetic_lifecycle: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = str(Path(__file__).parents[2])
    esphome_cmd = [sys.executable, "-c", _FAKE_ESPHOME.format(repo=repo)]
    for module in (devices_controller, firmware_controller):
        monkeypatch.setattr(module, "find_esphome_cmd", lambda: esphome_cmd)

    async with single_device_dashboard(make_settings, tmp_path, _YAML) as db:
        assert db.devices is not None
        devices = db.devices
        renamed = tmp_path / "livingroom.yaml"

        def _built_from_the_saved_yaml() -> bool:
            device = devices.get_by_configuration("livingroom.yaml")
            return device is not None and device.expected_config_hash == _config_hash(renamed)

        def _shows_as_modified() -> bool:
            device = devices.get_by_configuration("livingroom.yaml")
            return device is not None and device.has_pending_changes

        migrate_metadata = devices._migrate_device_metadata

        async def _poll_then_migrate_metadata(old: str, new: str) -> None:
            await devices.poll()
            await migrate_metadata(old, new)

        monkeypatch.setattr(devices, "_migrate_device_metadata", _poll_then_migrate_metadata)

        rename_done = completed_job(db, JobType.RENAME)
        await devices.rename_device(
            configuration="kitchen.yaml", new_name="livingroom", new_friendly_name="Living Room"
        )
        await wait_until((tmp_path / "flashing").exists, 5, "the flash", interval=0.01)
        flashed_hash = _config_hash(renamed)

        await devices.update_config(configuration="kitchen.yaml", content=f"{_YAML}logger:\n")
        (tmp_path / "flashed").touch()
        await rename_done
        await wait_until(_built_from_the_saved_yaml, 5, "the first edit", interval=0.01)
        assert renamed.read_text(encoding="utf-8").endswith("logger:\n")
        # What the device announces once it runs the renamed firmware.
        devices._state_monitor.apply_config_hash("livingroom", flashed_hash)
        assert _shows_as_modified()

        await devices.update_config(
            configuration="kitchen.yaml", content=f"{_YAML}logger:\ncaptive_portal:\n"
        )
        await wait_until(_built_from_the_saved_yaml, 5, "the second edit", interval=0.01)
        await devices.poll()

        assert [d.configuration for d in devices.get_devices()] == ["livingroom.yaml"]
        assert [path.name for path in tmp_path.glob("*.yaml")] == ["livingroom.yaml"]
        saved = renamed.read_text(encoding="utf-8")
        assert saved.endswith("logger:\ncaptive_portal:\n")
        meta = parse_esphome_meta(saved)
        assert (meta.name, meta.friendly_name) == ("livingroom", "Living Room")
        assert _shows_as_modified()

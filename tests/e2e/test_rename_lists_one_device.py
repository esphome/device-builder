"""E2E: an OTA rename lists one device from the first scan to the last."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from ..conftest import MakeSettingsFactory, wait_until
from .conftest import single_device_dashboard


@pytest.mark.parametrize(
    ("upload_exit_code", "kept", "dropped"),
    [
        pytest.param(0, "livingroom.yaml", "kitchen.yaml", id="flashed"),
        pytest.param(1, "kitchen.yaml", "livingroom.yaml", id="flash_failed"),
    ],
)
async def test_rename_lists_one_device_throughout(
    make_settings: MakeSettingsFactory,
    _hermetic_lifecycle: None,
    tmp_path: Path,
    upload_exit_code: int,
    kept: str,
    dropped: str,
) -> None:
    """Both YAMLs are on disk until the chain ends, but no scan lists the pair."""
    async with single_device_dashboard(
        make_settings, tmp_path, "esphome:\n  name: kitchen\n"
    ) as db:
        assert db.firmware is not None
        assert db.devices is not None
        db.firmware.state.esphome_cmd = [
            sys.executable,
            "-c",
            f"import sys; sys.exit({upload_exit_code} if 'upload' in sys.argv else 0)",
        ]
        await db.devices.rename_device(configuration="kitchen.yaml", new_name="livingroom")
        # Stands in for what the finished compile stores under the new name.
        store = db.devices._metadata_store
        store.update("livingroom.yaml", expected_config_hash="1234abcd")

        scans = []
        async with asyncio.timeout(10):
            while (tmp_path / dropped).exists():
                await db.devices.poll()
                scans.append([d.configuration for d in db.devices.get_devices()])
        await db.devices.poll()

        assert scans[0] == ["kitchen.yaml"]
        assert all(len(scan) == 1 for scan in scans)
        assert [d.configuration for d in db.devices.get_devices()] == [kept]
        staged = db.firmware.state.staged_renames
        await wait_until(
            lambda: not staged and not store.get(dropped), 5, f"{dropped} to leave nothing behind"
        )

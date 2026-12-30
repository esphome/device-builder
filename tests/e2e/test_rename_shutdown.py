"""E2E: stopping the dashboard once a rename has flashed the device still completes it."""

from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from esphome_device_builder import device_builder
from esphome_device_builder.controllers.config import get_device_metadata
from esphome_device_builder.helpers import build_artifacts

from ..conftest import MakeSettingsFactory, record_argv_esphome, wait_until
from .conftest import single_device_dashboard


@pytest.mark.parametrize("stop_during", ["file swap", "history write"])
async def test_shutdown_after_the_flash_completes_the_rename(
    stop_during: str,
    make_settings: MakeSettingsFactory,
    _hermetic_lifecycle: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the renamed YAML is left, with its labels, and its job is completed on disk."""
    reached = threading.Event()
    # Set once the stop has cancelled the job's worker.
    worker_cancelled = threading.Event()
    quiesce = device_builder.quiesce_uncancellable

    async def _quiesce(timeout: float) -> None:
        worker_cancelled.set()
        await quiesce(timeout)

    monkeypatch.setattr(device_builder, "quiesce_uncancellable", _quiesce)

    async with single_device_dashboard(
        make_settings, tmp_path, "esphome:\n  name: kitchen\n"
    ) as db:
        assert db.devices is not None
        assert db.firmware is not None
        firmware = db.firmware
        persist_jobs = firmware._persist_jobs
        migrate_metadata = db.devices._migrate_device_metadata

        def _slow_wipe(configuration: str) -> None:
            if configuration == "kitchen.yaml":
                reached.set()
                worker_cancelled.wait(timeout=8)

        async def _slow_persist() -> None:
            if any(job.is_rename_tail and job.is_terminal for job in firmware.state.jobs.values()):
                reached.set()
                await wait_until(worker_cancelled.is_set, 8, "the worker's cancel")
            await persist_jobs()

        async def _slow_migrate(old: str, new: str) -> None:
            await wait_until(worker_cancelled.is_set, 8, "the worker's cancel")
            await migrate_metadata(old, new)

        if stop_during == "file swap":
            monkeypatch.setattr(build_artifacts, "wipe_device_build_dir", _slow_wipe)
        else:
            monkeypatch.setattr(firmware, "_persist_jobs", _slow_persist)
        monkeypatch.setattr(db.devices, "_migrate_device_metadata", _slow_migrate)
        record_argv_esphome(firmware.state, tmp_path / "argv.jsonl")
        await db.devices._shared_sidecar.update("kitchen.yaml", labels=["a"])

        await db.devices.rename_device(configuration="kitchen.yaml", new_name="livingroom")
        await wait_until(reached.is_set, 8, f"the {stop_during}")

    assert [path.name for path in tmp_path.glob("*.yaml")] == ["livingroom.yaml"]
    # The stopped dashboard has shut the loop's default executor down.
    with ThreadPoolExecutor(1) as pool:
        metadata = await asyncio.get_running_loop().run_in_executor(
            pool, get_device_metadata, tmp_path, "livingroom.yaml"
        )
    assert metadata.get("labels") == ["a"]
    stored = json.loads((tmp_path / ".device-builder.json").read_text(encoding="utf-8"))
    assert [(job["job_type"], job["status"]) for job in stored["_firmware_jobs"]] == [
        ("compile", "completed"),
        ("rename", "completed"),
    ]

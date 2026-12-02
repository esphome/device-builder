"""Coverage for ``FirmwareController.prune_build_env`` and its ``esphome prune`` command."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from esphome_device_builder.controllers.firmware import cli
from esphome_device_builder.helpers.api import CommandError
from esphome_device_builder.models import ErrorCode, FirmwareJob, JobStatus, JobType
from tests.controllers.firmware.conftest import (
    BareFirmwareControllerFactory,
    FirmwareControllerFactory,
    run_until_terminal,
    wire_real_queue,
)


@pytest.fixture
def prune_capable_esphome(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report an installed esphome that has the ``prune`` command."""
    monkeypatch.setattr(cli, "_installed_esphome_version", "2026.12.0")


@pytest.mark.usefixtures("prune_capable_esphome")
async def test_prune_build_env_queues_a_global_prune_job(
    firmware_controller_factory: FirmwareControllerFactory,
) -> None:
    """The handler returns a queued ``PRUNE_BUILD_ENV`` job with no configuration."""
    controller = firmware_controller_factory(with_queue=True)

    job = await controller.prune_build_env(client=object(), message_id="m1")

    assert job.status == JobStatus.QUEUED
    assert job.job_type == JobType.PRUNE_BUILD_ENV
    assert job.configuration == ""
    assert await controller.get_job(job_id=job.job_id) is job


@pytest.mark.usefixtures("prune_capable_esphome")
async def test_prune_build_env_runs_on_the_compile_lane(
    firmware_controller_factory: FirmwareControllerFactory,
) -> None:
    """A prune job shares the compile lane, so it never overlaps a local compile."""
    controller = firmware_controller_factory(with_queue=True)

    job = await controller.prune_build_env()

    assert controller.state.lane_for(job) is controller.state.compile_lane


@pytest.mark.usefixtures("prune_capable_esphome")
async def test_prune_build_env_leaves_other_jobs_alone(
    firmware_controller_factory: FirmwareControllerFactory,
) -> None:
    """Queueing a prune cancels neither an in-flight build nor an earlier prune."""
    compile_job = FirmwareJob(
        job_id="c1",
        configuration="kitchen.yaml",
        job_type=JobType.COMPILE,
        status=JobStatus.RUNNING,
    )
    controller = firmware_controller_factory(compile_job, with_queue=True)

    first = await controller.prune_build_env()
    second = await controller.prune_build_env()

    assert compile_job.status == JobStatus.RUNNING
    assert first.status == JobStatus.QUEUED
    assert second.status == JobStatus.QUEUED


@pytest.mark.parametrize("version", ["2026.11.2", "2026.11.0b3", "not-a-version"])
async def test_prune_build_env_refuses_an_esphome_without_prune(
    version: str,
    firmware_controller_factory: FirmwareControllerFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An esphome older than the first ``prune`` release fails with ``PRECONDITION_FAILED``."""
    monkeypatch.setattr(cli, "_installed_esphome_version", version)
    controller = firmware_controller_factory(with_queue=True)

    with pytest.raises(CommandError) as excinfo:
        await controller.prune_build_env()

    assert excinfo.value.code == ErrorCode.PRECONDITION_FAILED
    assert await controller.get_jobs() == []


@pytest.mark.parametrize("version", ["2026.12.0", "2026.12.0-dev", "2026.12.0b1", "2027.1.0"])
def test_require_prune_support_accepts_the_first_prune_release_line(
    version: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every build of the 2026.12 release line and later counts as having ``prune``."""
    monkeypatch.setattr(cli, "_installed_esphome_version", version)

    cli.require_prune_support()


def test_build_command_for_prune_build_env_has_no_configuration(
    tmp_path: Path,
    bare_firmware_controller_factory: BareFirmwareControllerFactory,
) -> None:
    """``PRUNE_BUILD_ENV`` runs ``esphome --dashboard prune`` with no positional or port."""
    controller = bare_firmware_controller_factory(esphome_cmd=["esphome"], with_mock_db=True)

    cmd = controller._build_command(JobType.PRUNE_BUILD_ENV, str(tmp_path), port="/dev/ttyUSB0")

    assert cmd == ["esphome", "--dashboard", "prune"]


def test_prune_job_does_not_gate_uploads() -> None:
    """A prune removes no build artifacts, so a flash need not wait for it."""
    job = FirmwareJob(job_id="p1", configuration="", job_type=JobType.PRUNE_BUILD_ENV)

    assert not job.wipes_local_build_tree


@pytest.mark.usefixtures("prune_capable_esphome")
async def test_run_queue_routes_prune_build_env_through_prune_subprocess(
    firmware_controller_factory: FirmwareControllerFactory, tmp_path: Path
) -> None:
    """A queued prune job spawns ``esphome --dashboard prune`` and completes on exit 0."""
    controller = firmware_controller_factory(with_queue=True, with_terminate=True)
    wire_real_queue(controller)
    argv_log = tmp_path / "argv.json"
    script = f"import json, sys\nopen({str(argv_log)!r}, 'w').write(json.dumps(sys.argv))\n"
    controller.state.esphome_cmd = [sys.executable, "-c", script]

    job = await controller.prune_build_env()
    captured = await run_until_terminal(controller)

    assert job.status == JobStatus.COMPLETED
    assert captured["job_completed"]
    # argv[0] is CPython's ``-c`` placeholder.
    assert json.loads(argv_log.read_text(encoding="utf-8"))[1:] == ["--dashboard", "prune"]

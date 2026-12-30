"""Keep edits saved to a device's old YAML while, or after, a rename flashes it."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from ...helpers.api import CommandError
from ...helpers.async_ import run_in_executor
from ...helpers.device_config import read_device_config
from ...helpers.device_yaml import parse_esphome_meta
from ...helpers.text import text_hash
from ...helpers.yaml import write_user_yaml
from ...models import ErrorCode, FirmwareJob
from .mutations_simple import renamed_yaml
from .write_locks import yaml_write_locks

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from ..config.settings import DashboardSettings
    from .controller import DevicesController


@asynccontextmanager
async def rename_swap(controller: DevicesController, job: FirmwareJob) -> AsyncIterator[None]:
    """Hold both YAMLs' write locks, with edits made to the old one carried to the new one."""
    async with yaml_write_locks(controller, (job.configuration, job.new_filename)):
        if await run_in_executor(_carry_edits_over, controller._db.settings, job):
            await controller._commit_history(
                job.new_filename, f"Keep edits of {job.configuration} in {job.new_filename}"
            )
            controller._after_yaml_write(job.new_filename)
        yield
        controller.state.renamed[job.configuration] = job


async def save_device_yaml(controller: DevicesController, configuration: str, content: str) -> None:
    """Save *content*, to the renamed YAML once a rename has removed *configuration*."""
    being_renamed = configuration in controller._get_staged_renames().values()
    if not being_renamed and configuration not in controller.state.renamed:
        await controller._refuse_name_twin(configuration)
        await controller._persist_yaml_mutation(
            configuration, content, message=f"Edit {configuration}"
        )
        return
    try:
        await _replace(controller, configuration, content)
    except CommandError as err:
        job = controller.state.renamed.get(configuration)
        if job is None or err.code is not ErrorCode.NOT_FOUND:
            raise
        await _replace(controller, job.new_filename, _renamed(content, job))


def _carry_edits_over(settings: DashboardSettings, job: FirmwareJob) -> bool:
    """Write an edited old YAML, renamed, over the new one; True when it did. Blocking."""
    old_path = settings.rel_path(job.configuration)
    if not job.old_yaml_hash or not old_path.exists():
        return False
    content = read_device_config(old_path, job.configuration)
    if text_hash(content) == job.old_yaml_hash:
        return False
    write_user_yaml(settings.rel_path(job.new_filename), _renamed(content, job))
    return True


def _renamed(content: str, job: FirmwareJob) -> str:
    """Return *content* with the names *job* sets; a friendly name edited in it stays."""
    edited = parse_esphome_meta(content).friendly_name != job.old_friendly_name
    return renamed_yaml(content, job.new_name, None if edited else job.new_friendly_name)


async def _replace(controller: DevicesController, configuration: str, content: str) -> None:
    """Save *content* over an existing *configuration*; ``NOT_FOUND`` when it is gone."""
    await controller.rewrite_yaml(
        configuration, lambda _current: (content, None), message=f"Edit {configuration}"
    )

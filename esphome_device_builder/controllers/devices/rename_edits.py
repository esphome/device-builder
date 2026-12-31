"""Keep edits saved to a device's old YAML while, or after, a rename flashes it."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

from ...helpers.api import CommandError
from ...helpers.async_ import run_in_executor
from ...helpers.config_layout import canonical_configuration
from ...helpers.device_config import raise_device_not_found, read_device_config
from ...helpers.device_yaml import parse_esphome_meta
from ...helpers.text import text_hash
from ...helpers.yaml import write_user_yaml
from ...models import ErrorCode, FirmwareJob
from .helpers import persist_if_unchanged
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
        device = controller.get_by_configuration(job.configuration)
        yield
        if device is not None:
            controller._pending_keys.rename(device.name, job.new_name)
        _remember(controller.state.renamed, job)


async def save_device_yaml(
    controller: DevicesController, configuration: str, content: str, expected: str | None = None
) -> None:
    """Save *content*, to the renamed YAML once a rename has removed *configuration*."""
    configuration = await run_in_executor(
        canonical_configuration, controller._db.settings.config_dir, configuration
    )
    being_renamed = configuration in controller._get_staged_renames().values()
    replaced = being_renamed or configuration in controller.state.renamed
    if expected is None and not replaced:
        await controller._refuse_name_twin(configuration)
        await controller._persist_yaml_mutation(
            configuration, content, message=f"Edit {configuration}"
        )
        return
    try:
        await _replace(controller, configuration, content, expected)
    except CommandError as err:
        job = controller.state.renamed.get(configuration)
        if job is None or err.code is not ErrorCode.NOT_FOUND:
            raise
        if expected is not None:
            expected = _renamed(expected, job)
        await _replace(controller, job.new_filename, _renamed(content, job), expected)


def _carry_edits_over(settings: DashboardSettings, job: FirmwareJob) -> bool:
    """Write an edited old YAML, renamed, over the new one; True when it did. Blocking."""
    old_path, new_path = settings.rel_path(job.configuration), settings.rel_path(job.new_filename)
    if not old_path.exists():
        return False
    content = read_device_config(old_path, job.configuration)
    if text_hash(content) == job.old_yaml_hash:
        return False
    renamed, current = _renamed(content, job), read_device_config(new_path, job.new_filename)
    if renamed == current:
        return False
    if text_hash(current) != job.new_yaml_hash:
        msg = f"{job.configuration} and {job.new_filename} both changed; keeping both"
        raise CommandError(ErrorCode.PRECONDITION_FAILED, msg)
    write_user_yaml(new_path, renamed)
    return True


def _remember(renamed: dict[str, FirmwareJob | None], job: FirmwareJob) -> None:
    """Record finished *job*; names an earlier rename freed lead to its new name too."""
    for name, earlier in renamed.items():
        if earlier is None or earlier.new_filename != job.configuration:
            continue
        new = job.new_friendly_name
        renamed[name] = replace(
            job,
            old_friendly_name=earlier.old_friendly_name,
            new_friendly_name=earlier.new_friendly_name if new is None else new,
        )
    renamed[job.configuration] = job


def _renamed(content: str, job: FirmwareJob) -> str:
    """Return *content* with the names *job* sets; a friendly name edited in it stays."""
    edited = parse_esphome_meta(content).friendly_name != job.old_friendly_name
    return renamed_yaml(content, job.new_name, None if edited else job.new_friendly_name)


async def _replace(
    controller: DevicesController, configuration: str, content: str, expected: str | None
) -> None:
    """Save *content* over an existing *configuration*; ``NOT_FOUND`` when it is gone."""
    message = f"Edit {configuration}"
    if expected is not None:
        await persist_if_unchanged(
            controller, configuration, content, expected=expected, message=message
        )
        return
    if (
        configuration in controller.state.renamed
        and configuration in controller._get_staged_renames()
    ):
        # Another device is being renamed to the name that this one had.
        raise_device_not_found(configuration)
    await controller.rewrite_yaml(configuration, lambda _current: (content, None), message=message)

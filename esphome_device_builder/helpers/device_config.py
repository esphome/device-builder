"""Read a device config by name, answering ``NOT_FOUND`` when it is missing."""

from __future__ import annotations

from typing import TYPE_CHECKING, NoReturn

from ..constants import SECRETS_FILENAME, secrets_file_override
from ..models import ErrorCode
from .api import CommandError
from .async_ import run_in_executor
from .config_layout import canonical_rel

if TYPE_CHECKING:
    from pathlib import Path

    from ..controllers.config.settings import DashboardSettings


def editor_path(settings: DashboardSettings, configuration: str) -> Path:
    """
    Return the file the editor reads and saves for *configuration*.

    The top-level ``secrets.yaml`` is ``$ESPHOME_SECRETS_FILE`` when set, even outside the
    config dir; everything else goes through ``settings.rel_path``.
    """
    if canonical_rel(configuration) == SECRETS_FILENAME and (override := secrets_file_override()):
        return override
    return settings.rel_path(configuration)


def raise_device_not_found(
    configuration: str, *, from_exc: BaseException | None = None
) -> NoReturn:
    """Raise ``NOT_FOUND`` for a missing device *configuration*."""
    err = CommandError(ErrorCode.NOT_FOUND, f"Device {configuration!r} not found")
    if from_exc is not None:
        raise err from from_exc
    raise err


def read_device_config(path: Path, configuration: str) -> str:
    """Read *configuration*'s YAML at *path*; ``NOT_FOUND`` when it is missing. Blocking."""
    try:
        return path.read_text("utf-8")
    except FileNotFoundError as err:
        raise_device_not_found(configuration, from_exc=err)


async def read_device_config_async(settings: DashboardSettings, configuration: str) -> str:
    """Read *configuration*'s YAML off the loop; ``NOT_FOUND`` when it is missing."""
    # ``rel_path`` resolves symlinks (blocking), so it runs in the executor too.
    return await run_in_executor(
        lambda: read_device_config(editor_path(settings, configuration), configuration)
    )

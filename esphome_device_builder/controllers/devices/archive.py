"""Archive / delete filesystem helpers for the devices controller."""

from __future__ import annotations

import logging
import shutil
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Any

from esphome.storage_json import StorageJSON

from ...helpers.api import CommandError
from ...helpers.async_ import run_in_executor
from ...helpers.build_artifacts import (
    remove_device_files,
    unlink_storage_sidecar,
    wipe_device_build_dir,
)
from ...helpers.config_layout import (
    name_shared_by_another_device,
    refuse_nested_device,
    refuse_nested_name_clash,
)
from ...helpers.device_yaml import parse_esphome_meta
from ...helpers.storage_path import resolve_storage_path
from ...helpers.uncancellable import run_to_completion
from ...helpers.validated_config_cache import unlink_validated_cache
from ...models import ErrorCode
from .helpers import _validate_archive_configuration, require_file_exists
from .write_locks import yaml_write_locks

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence

    from .controller import DevicesController

_LOGGER = logging.getLogger(__name__)


@contextmanager
def _translate_archive_fs_errors(configuration: str, *, archived: bool = False) -> Iterator[None]:
    """
    Map ``FileExistsError`` to INVALID_ARGS and ``FileNotFoundError`` to NOT_FOUND.

    *archived* selects the "Archived file" not-found prefix.
    """
    try:
        yield
    except FileExistsError as exc:
        raise CommandError(ErrorCode.INVALID_ARGS, str(exc)) from exc
    except FileNotFoundError as exc:
        prefix = "Archived file" if archived else "File"
        raise CommandError(ErrorCode.NOT_FOUND, f"{prefix} not found: {configuration}") from exc


@asynccontextmanager
async def _archive_locks(controller: DevicesController, configuration: str) -> AsyncIterator[None]:
    """Hold the write locks of *configuration* and its archived copy, in sorted order."""
    async with yaml_write_locks(controller, (configuration, f"archive/{configuration}")):
        yield


async def archive_single(controller: DevicesController, configuration: str) -> None:
    """Soft-delete: move the YAML into ``<config_dir>/archive/`` and wipe build artifacts."""
    settings = controller._db.settings
    config_dir = settings.config_dir
    if isinstance(configuration, str) and configuration:
        # Ahead of the basename check, so a nested device gets the message that says why.
        await run_in_executor(refuse_nested_device, config_dir, configuration, "Archiving")
    _validate_archive_configuration(configuration)

    def _archive_sync() -> None:
        # rel_path resolves symlinks (blocking), so it runs here, not on the loop.
        config_path = settings.rel_path(configuration)
        require_file_exists(config_path, configuration)
        archive_dir = config_dir / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        target = archive_dir / configuration
        if target.exists():
            # Refuse rather than auto-rename; the StorageJSON sidecar
            # is filename-keyed, so unarchiving a ``<name> (2).yaml``
            # later would lose the cached state.
            msg = (
                f"Cannot archive {configuration}: an archived config "
                "with the same name already exists. Unarchive or "
                "permanently delete the existing archive first."
            )
            raise FileExistsError(msg)
        # Wipe build dir + StorageJSON first; deliberate divergence
        # from the upstream dashboard. Our ``ext_storage_path`` is
        # per-filename keyed, so a future same-name device would
        # otherwise inherit the archived device's stale
        # firmware_bin_path / loaded_integrations / target_platform.
        # Also when a device file shares the name: whose build that state is can't be
        # told, so it goes too and the twin regenerates its own rather than inherit ours.
        wipe_device_build_dir(configuration)
        shutil.move(str(config_path), str(target))
        unlink_storage_sidecar(configuration)
        unlink_validated_cache(configuration)

    # Hold both per-file write locks across the move + history commit so a
    # concurrent editor save to the same config can't interleave with the
    # archive's removal commit (same serialisation as ``_persist_yaml_mutation``).
    async def _locked() -> None:
        async with _archive_locks(controller, configuration):
            with _translate_archive_fs_errors(configuration):
                await run_in_executor(_archive_sync)
            # Drop volatile fields across both stores: live mDNS state and
            # build-dir caches in the data_dir store, plus ``mac_address``
            # in the shared sidecar (intrinsic to the physical board, but
            # volatile across YAML → board re-bindings on unarchive).
            # Identity fields (board_id / friendly_name / comment / labels)
            # survive so unarchive restores user-visible state.
            await controller._clear_volatile_device_metadata(configuration)
            # The active YAML left the config dir; record it as a removal so
            # the pre-archive content is restorable from history.
            await controller._commit_history(configuration, f"Archive {configuration}")

    await run_to_completion(_locked(), name=f"archive {configuration}")


async def unarchive_single(controller: DevicesController, configuration: str) -> None:
    """Move an archived YAML back into the active config_dir; refuse on filename clash."""
    _validate_archive_configuration(configuration)
    config_dir = controller._db.settings.config_dir
    archive_path = config_dir / "archive" / configuration
    settings = controller._db.settings

    def _unarchive_sync() -> None:
        target = settings.rel_path(configuration)
        require_file_exists(archive_path, configuration, archived=True)
        if target.exists():
            msg = (
                f"Cannot unarchive {configuration}: an active config "
                f"with the same name already exists"
            )
            raise FileExistsError(msg)
        refuse_nested_name_clash(config_dir, configuration)
        shutil.move(str(archive_path), str(target))

    async def _locked() -> None:
        async with _archive_locks(controller, configuration):
            with _translate_archive_fs_errors(configuration, archived=True):
                await run_in_executor(_unarchive_sync)

    await run_to_completion(_locked(), name=f"unarchive {configuration}")


def list_archived_sync(controller: DevicesController) -> list[dict[str, Any]]:
    """Read ``<config_dir>/archive/`` and parse each YAML's meta block."""
    archive_dir = controller._db.settings.config_dir / "archive"
    if not archive_dir.is_dir():
        return []
    results: list[dict[str, Any]] = []
    for path in sorted(archive_dir.iterdir()):
        if path.suffix not in (".yaml", ".yml") or path.name.startswith("."):
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except OSError:
            _LOGGER.debug("Failed to read archived YAML %s", path, exc_info=True)
            continue
        name, friendly_name, comment, _ = parse_esphome_meta(content)
        if not name or not friendly_name or comment is None:
            # Sparse ``esphome:`` block; fall back to StorageJSON so legacy
            # archives (and externally-dropped files) still surface a label.
            storage = StorageJSON.load(resolve_storage_path(path.name))
            if storage is not None:
                name = name or storage.name
                friendly_name = friendly_name or storage.friendly_name
                if comment is None:
                    comment = storage.comment
        results.append(
            {
                "configuration": path.name,
                "name": name or path.stem,
                "friendly_name": friendly_name or name or path.stem,
                "comment": comment,
            }
        )
    return results


async def delete_archived_single(controller: DevicesController, configuration: str) -> None:
    """Permanently remove an archived YAML and its sidecars."""
    _validate_archive_configuration(configuration)
    config_dir = controller._db.settings.config_dir
    archive_path = config_dir / "archive" / configuration
    settings = controller._db.settings

    def _delete_all() -> bool:
        # Resolve first: a refused (escaping) active path must leave the archive intact.
        active_path = settings.rel_path(configuration)
        require_file_exists(archive_path, configuration, archived=True)
        archive_path.unlink()
        if active_path.exists():
            # An active config with the same filename owns the
            # sidecars and metadata now; leave them alone.
            return False
        # A device file elsewhere with this name owns the file-name keyed sidecars,
        # but not the path-keyed metadata.
        if not name_shared_by_another_device(config_dir, configuration):
            unlink_storage_sidecar(configuration)
            unlink_validated_cache(configuration)
        return True

    async def _locked() -> None:
        async with _archive_locks(controller, configuration):
            with _translate_archive_fs_errors(configuration, archived=True):
                purge_metadata = await run_in_executor(_delete_all)
            if purge_metadata:
                # Drop the per-device metadata entry (both the store +
                # shared identity sidecar) on the event loop side and
                # flush immediately; a quick restart after the delete
                # mustn't resurrect a stale entry.
                await controller._delete_device_metadata(configuration)

    await run_to_completion(_locked(), name=f"delete archived {configuration}")


async def delete_single(controller: DevicesController, configuration: str) -> None:
    """Delete a single device and all associated files."""
    config_dir = controller._db.settings.config_dir

    def _delete_all() -> None:
        # rel_path resolves symlinks (blocking), so it runs here, not on the loop.
        config_path = controller._db.settings.rel_path(configuration)
        # Existence check stays inside the executor; Path.exists
        # performs a filesystem stat and would block the event
        # loop otherwise.
        require_file_exists(config_path, configuration)
        # Wipe build dir first (inside the helper) so a partial failure later leaves the
        # user able to retry the delete. Also when a device file shares the name: whose
        # build the file-name keyed state is can't be told, so the twin regenerates its own.
        remove_device_files(config_path, configuration)
        (config_dir / ".trash" / configuration).unlink(missing_ok=True)
        (config_dir / ".archive" / f"{configuration}.json").unlink(missing_ok=True)

    # Per-file write lock so the removal commit can't interleave with a
    # concurrent editor save's commit on the same config (uniform with
    # ``_persist_yaml_mutation``).
    async def _locked() -> None:
        async with controller._yaml_write_lock(configuration):
            await run_in_executor(_delete_all)
            await controller._delete_device_metadata(configuration)
            # Record the removal in git so the YAML stays restorable from
            # history even though its (regenerable) build artifacts are gone.
            await controller._commit_history(configuration, f"Delete {configuration}")

    await run_to_completion(_locked(), name=f"delete {configuration}")


async def run_bulk_per_device(
    controller: DevicesController,
    configurations: list[str],
    action: Callable[[str], Awaitable[None]],
) -> list[dict[str, Any]]:
    """Run *action* per configuration; one ``{configuration, success, error?}`` dict each."""
    return await run_bulk_per_row(controller, configurations, action, lambda c: c)


async def run_bulk_per_row[T](
    controller: DevicesController,
    rows: Sequence[T],
    action: Callable[[T], Awaitable[None]],
    get_configuration: Callable[[T], str],
) -> list[dict[str, Any]]:
    """Run *action* per row; one result row per input row in input order.

    Use when each row carries payload beyond a bare configuration
    string. Duplicate configurations produce duplicate result rows;
    last-write-wins on disk. ``get_configuration`` is called on
    failures too, so it must tolerate malformed rows — return
    ``""`` for "couldn't extract".
    """
    results: list[dict[str, Any]] = []
    for row in rows:
        configuration = get_configuration(row)
        try:
            await action(row)
            results.append({"configuration": configuration, "success": True})
        except Exception as exc:  # noqa: BLE001 — batch op: per-row error captured into the result row
            results.append(
                {
                    "configuration": configuration,
                    "success": False,
                    "error": str(exc),
                }
            )
    await controller._scanner.scan()
    return results

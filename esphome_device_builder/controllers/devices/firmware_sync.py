"""Firmware-job → device-state sync helpers."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from esphome.storage_json import StorageJSON

from ...helpers.async_ import run_in_executor
from ...helpers.config_hash import compute_yaml_config_hash
from ...helpers.event_bus import Event
from ...helpers.remote_build_layout import (
    parse_from_configuration as parse_remote_build_path,
)
from ...helpers.storage_path import resolve_storage_path
from ...models import COMPILING_JOB_TYPES, JobLifecycleData, JobSource, JobStatus, JobType

if TYPE_CHECKING:
    from .controller import DevicesController

_LOGGER = logging.getLogger(__name__)

# Delay before the post-flash Native-API version re-probe so the device
# has time to reboot into the new image before we connect.
_POST_FLASH_VERSION_REPROBE_DELAY = 60

# A deep-sleep device is only awake briefly after the reboot, so the single
# 60s probe above would miss it. Fire a tight burst on this cadence across the
# reboot + awake window instead; each tick is a no-op once the device is
# re-seen over mDNS.
_DEEP_SLEEP_REPROBE_INTERVAL = 5
_DEEP_SLEEP_REPROBE_WINDOW = 40


def on_job_completed(controller: DevicesController, event: Event[JobLifecycleData]) -> None:
    """
    Refresh a device's cached state after a successful firmware job.

    Without this hook, a freshly-flashed device keeps its stale
    ``has_pending_changes=True`` (the still-orange "update
    pending" dot) since the disk scanner only re-evaluates on
    YAML stat change.

    COMPILE / INSTALL also recompute ``expected_config_hash``;
    UPLOAD reuses the prior compile's.
    """
    job = event.data["job"]
    if job.status != JobStatus.COMPLETED:
        return
    job_type = job.job_type
    if job_type == JobType.RENAME:
        # A completed rename swapped the old YAML for one with a
        # different filename; full scan is the
        # simplest way to pick up both transitions. First migrate
        # the device's filename-keyed metadata (labels / comment /
        # board_id live in the sidecar) so the scan rebuilds it
        # under the new name instead of starting fresh and dropping
        # the user's labels.
        new_name = job.new_name.removesuffix(".yaml").removesuffix(".yml")
        old_configuration = job.configuration
        if new_name and old_configuration:
            new_configuration = f"{new_name}.yaml"
            controller._db.create_background_task(
                migrate_metadata_then_scan(
                    controller,
                    old_configuration,
                    new_configuration,
                    new_esphome_name=new_name,
                    new_friendly_name=job.new_friendly_name,
                    repository_migrated=job.repository_migrated,
                )
            )
        else:
            controller._db.create_background_task(controller._scanner.scan())
        return
    configuration = job.configuration
    if not configuration:
        return
    if parse_remote_build_path(configuration) is not None:
        # Receiver-side remote-build job; the YAML belongs to
        # a paired offloader, not this dashboard.
        return
    if job_type == JobType.CLEAN:
        # ``esphome clean`` wipes the build tree; the
        # build-size cache is now stale and the worker's
        # pair-equality short-circuit clears the cached triple
        # so the drawer / table flip back to the placeholder.
        controller._build_size.request(configuration)
        return
    # No artifacts come back from a remote analysis, so no local build_info.json.
    remote_analysis = job_type is JobType.ANALYZE_MEMORY and job.source is JobSource.REMOTE
    recompute_hash = job_type in COMPILING_JOB_TYPES and not remote_analysis
    flashed = job_type in (JobType.UPLOAD, JobType.INSTALL)
    if not (recompute_hash or flashed):
        return
    bootloader_only = job_type is JobType.UPLOAD and job.flash_bootloader
    if flashed and not bootloader_only:
        # A bootloader-only upload replaces no app, so its record stands.
        # Cleared here, not in the background refresh, so a following job's
        # address-cache read can't race it.
        controller._clear_deployed_name(configuration)
    # Routed through the controller's bound delegate so tests
    # that monkeypatch ``_refresh_after_firmware_job`` on the
    # instance still intercept.
    controller._db.create_background_task(
        controller._refresh_after_firmware_job(
            configuration, recompute_hash=recompute_hash, flashed=flashed
        )
    )


async def refresh_after_job(
    controller: DevicesController,
    configuration: str,
    *,
    recompute_hash: bool,
    flashed: bool,
) -> None:
    """
    Persist the YAML's freshly-compiled hash and reload the device.

    Always reloads after the optional hash recompute so the
    mtime side of ``has_pending_changes`` flips. When *flashed*,
    optimistically pins ``deployed_config_hash`` + ``deployed_version``
    so the dot and the "update available" badge clear immediately
    rather than waiting on the rebooted device's mDNS announce, then
    schedules a delayed Native-API re-probe to confirm the running
    version (the only signal of a rollback when mDNS can't reach us).
    """
    if recompute_hash:
        await controller._persist_expected_config_hash(configuration)
    await controller._scanner.reload(configuration)
    if flashed:
        await controller._sync_deployed_state_after_flash(configuration)
        controller._schedule_version_reprobe(configuration)
    # A real compile moves the build-size cache's freshness
    # pair (build-dir mtime + ``build_info.json`` mtime); the
    # worker short-circuits when the pair didn't actually move
    # (e.g. UPLOAD-only).
    controller._build_size.request(configuration)


async def persist_expected_config_hash(controller: DevicesController, configuration: str) -> None:
    """
    Read the canonical config_hash from build_info.json and persist it.

    Read rather than recompute: ``CORE.config_hash`` is
    sensitive to post-codegen state (id-pinning, default
    backfill, normalisation) that ``read_config`` alone doesn't
    apply, so reproducing the build's hash in-process is
    fragile (verified against ``acfloatmonitor32.yaml``:
    pre-codegen ``f3e21d5a`` vs firmware-baked ``5a94a12d``).
    Logs a warning rather than failing on a missing or
    malformed ``build_info.json`` so an upstream ESPHome
    shape change surfaces visibly.
    """
    # ``rel_path`` resolves symlinks (blocking ``os.path.abspath``) — executor.
    yaml_path = await run_in_executor(controller._db.settings.rel_path, configuration)
    new_hash = await compute_yaml_config_hash(yaml_path)
    if not new_hash:
        _LOGGER.warning(
            "Could not read config_hash from build_info.json for %s; "
            "the drawer's Local hash may stay stale until the next "
            "flash. If this persists across compiles, check that "
            "ESPHome's build_info.json schema hasn't changed.",
            configuration,
        )
        return
    controller._metadata_store.update(configuration, expected_config_hash=new_hash)
    _LOGGER.debug("Stored expected_config_hash for %s: %s", configuration, new_hash)


async def sync_deployed_state_after_flash(
    controller: DevicesController, configuration: str
) -> None:
    """
    Optimistically align ``deployed_config_hash`` + ``deployed_version`` with the flash.

    A successful flash means the freshly-compiled binary is on the
    device, so its ``expected_config_hash`` and
    ``StorageJSON.esphome_version`` describe what the device now runs.
    Driving both through ``apply_config_hash`` / ``apply_version`` lets
    the existing ``_on_*_change`` callbacks write the fields, fire
    ``DEVICE_UPDATED``, and seed the monitor's cache so the rebooted
    device's matching announce deduplicates. Clears the orange dot and
    the "update available" badge without waiting on an mDNS announce —
    one that never arrives in mDNS-dark deployments (Docker-bridge).
    """
    device = controller._scanner.get_by_configuration(configuration)
    if device is None:
        return
    if device.expected_config_hash:
        controller._state_monitor.apply_config_hash(device.name, device.expected_config_hash)
    version = await asyncio.to_thread(_read_compiled_esphome_version, configuration)
    if version:
        controller._state_monitor.apply_version(device.name, version)
    # First-party evidence: the flash this dashboard just performed
    # backs the pinned identity even where no mDNS broadcast can reach
    # us — the mDNS-dark case the clear paths deliberately never
    # demote. The monitor refuses the stamp for an mdns-owned api
    # device, where the announce vouches instead.
    controller._state_monitor.apply_deployed_identity_live(device.name, live=True)


def schedule_version_reprobe(controller: DevicesController, configuration: str) -> None:
    """
    Arm the post-flash Native-API version re-probe(s).

    A normal device gets one probe ~60s after the flash, letting it
    reboot into the new image before we connect. A deep-sleep device
    (``Device.uses_deep_sleep``) is only awake briefly, so it gets a
    tight burst across the reboot + awake window (each tick a no-op once
    the device is re-seen over mDNS). Either way the re-probe confirms
    the optimistically-pinned version (and catches a rollback) where
    mDNS can't reach us. Re-arming for the same configuration cancels the
    prior timer so a rapid re-flash doesn't stack probes; the handle is
    tracked on the controller so ``stop`` can cancel anything still
    pending.
    """
    existing = controller._reprobe_timers.pop(configuration, None)
    if existing is not None:
        existing.cancel()
    device = controller._scanner.get_by_configuration(configuration)
    loop = asyncio.get_running_loop()
    delay: float
    deadline: float | None
    interval: float | None
    if device is not None and device.uses_deep_sleep:
        # A deep-sleep device is only awake briefly; probe on the burst cadence,
        # re-arming until the awake-window deadline passes.
        delay = interval = _DEEP_SLEEP_REPROBE_INTERVAL
        deadline = loop.time() + _DEEP_SLEEP_REPROBE_WINDOW
    else:
        delay = _POST_FLASH_VERSION_REPROBE_DELAY
        interval = deadline = None
    controller._reprobe_timers[configuration] = loop.call_later(
        delay, _fire_version_reprobe, controller, configuration, deadline, interval
    )


async def migrate_metadata_then_scan(
    controller: DevicesController,
    old_configuration: str,
    new_configuration: str,
    *,
    new_esphome_name: str | None = None,
    new_friendly_name: str | None = None,
    repository_migrated: bool = False,
) -> None:
    """Move the renamed device's metadata before the scan rebuilds it."""
    # The tail flashed the new name; a completed RENAME reaches no other clear.
    controller._clear_deployed_name(old_configuration)
    repository = controller._db.firmware_repository
    if repository is not None and not repository_migrated:
        try:
            await repository.rename_configuration(
                old_configuration,
                new_configuration,
                new_esphome_name=new_esphome_name,
                new_friendly_name=new_friendly_name,
            )
        except Exception:
            _LOGGER.exception(
                "Failed to rename firmware repository entries from %s to %s",
                old_configuration,
                new_configuration,
            )
    await migrate_metadata(controller, old_configuration, new_configuration)
    await rescan_renamed(controller, new_configuration)


async def migrate_metadata(
    controller: DevicesController, old_configuration: str, new_configuration: str
) -> None:
    """Move the renamed device's metadata; a failure is logged, not raised."""
    try:
        await controller._migrate_device_metadata(old_configuration, new_configuration)
    except Exception:
        # A migration failure must not skip the scan — the renamed
        # device's ONLINE/OFFLINE transitions still need picking up.
        _LOGGER.exception(
            "Failed to migrate metadata from %s to %s on rename; scanning anyway",
            old_configuration,
            new_configuration,
        )


async def rescan_renamed(controller: DevicesController, new_configuration: str) -> None:
    """Reload *new_configuration* and rescan so its migrated sidecar reaches RAM."""
    # The renamed YAML was written before the migration (at queue time on
    # the OTA path), so a poll scan has usually already indexed it
    # label-less; force a reload so the migrated sidecar reaches RAM.
    await controller._scanner.reload(new_configuration)
    await controller._scanner.scan()


def _fire_version_reprobe(
    controller: DevicesController,
    configuration: str,
    deadline: float | None = None,
    interval: float | None = None,
) -> None:
    """
    Timer callback: ask the monitor to verify the device's running version.

    A no-op if the device vanished. ``request_reprobe`` honours the
    monitor's ``priority_for != MDNS`` guard, so a device already seen
    fresh over mDNS is skipped. When *deadline* / *interval* are given (a
    deep-sleep device's brief awake window), re-arm every *interval*
    until the deadline passes, since one probe would miss the window. It
    deliberately does not short-circuit on the device's ONLINE state,
    which right after a flash is the stale pre-reboot reading.

    What bounds the reprobe count: each tick force-requests a probe,
    which intentionally bypasses the api-info failure cooldown so a
    still-rebooting device isn't backed off past its wake. The *deadline*
    (not the cooldown) is the bound, to ~``window / interval`` probes.
    ``request_reprobe`` keys a set, so repeated ticks don't stack; the
    monitor's mDNS-ownership gate turns the remaining ticks into no-ops
    once the device re-announces; and the api-info sweep serialises and
    caps probes, so this never fans out into concurrent dials.
    """
    controller._reprobe_timers.pop(configuration, None)
    device = controller._scanner.get_by_configuration(configuration)
    if device is None:
        return
    controller._state_monitor.api_info.request_reprobe(device.name)
    if deadline is None or interval is None:
        return
    loop = asyncio.get_running_loop()
    if loop.time() + interval <= deadline:
        controller._reprobe_timers[configuration] = loop.call_later(
            interval, _fire_version_reprobe, controller, configuration, deadline, interval
        )


def _read_compiled_esphome_version(configuration: str) -> str:
    """Read ``esphome_version`` from the device's StorageJSON; ``""`` on miss."""
    storage = StorageJSON.load(resolve_storage_path(configuration))
    if storage is None or not storage.esphome_version:
        return ""
    return str(storage.esphome_version)

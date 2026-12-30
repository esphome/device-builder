"""
Devices controller — device CRUD, file watching, CLI operations, state management.

WS command surface plus the supporting state-monitor / scanner /
MQTT-coordinator glue. Pure data and free helpers live in
``constants.py`` and ``helpers.py``; the class itself lives here.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from esphome.core import CORE
from esphome.storage_json import ignored_devices_storage_path
from esphome.zeroconf import AsyncEsphomeZeroconf

from ...constants import SECRETS_FILENAME, is_secrets_file
from ...helpers.api import CommandError, api_command
from ...helpers.async_ import create_logged_task, drain_tasks, run_in_executor
from ...helpers.build_size import BuildSizeRefreshResult
from ...helpers.config_layout import refuse_device_name_clash
from ...helpers.device_config import read_device_config, read_device_config_async
from ...helpers.device_yaml import board_requires_wifi
from ...helpers.event_bus import Event
from ...helpers.secrets_state import (
    SecretsContentError,
    read_secrets_yaml,
    set_wifi_secrets,
    validate_secrets_content,
    wifi_secrets_defined,
)
from ...helpers.sibling_cli import find_esphome_cmd
from ...helpers.storage import ShutdownCallback, drain_shutdown_callbacks
from ...helpers.uncancellable import run_to_completion
from ...helpers.yaml import write_user_yaml
from ...models import (
    OTA_PORT,
    AddComponentResponse,
    Device,
    DeviceEventData,
    DeviceReachabilityData,
    DevicesResponse,
    DeviceState,
    DeviceTroubleshootResult,
    ErrorCode,
    EventType,
    ImportBundleResponse,
    JobLifecycleData,
    ReachabilitySource,
    UpdateDeviceResponse,
    WizardResponse,
)
from .._build_size_refresher import BuildSizeRefresher
from .._device_mqtt_coordinator import DeviceMqttCoordinator
from .._device_scanner import DeviceScanner, ScanChange
from .._device_state_monitor import DeviceStateMonitor
from .._reachability_tracker import ReachabilityTracker
from ..version_history import GIT_COMMIT_ERRORS
from . import (
    add_component,
    archive,
    backtrace,
    encryption_key,
    encryption_key_lookup,
    firmware_sync,
    importable,
    logs,
    mutations_clone,
    mutations_create,
    mutations_import_bundle,
    mutations_simple,
    mutations_yaml,
    reachability,
    refine,
    rename_edits,
    scan_change,
    search,
    state_callbacks,
    storage_regen,
    troubleshoot,
    validate,
)
from ._ignored_devices_store import SAVE_DELAY as _IGNORED_DEVICES_SAVE_DELAY
from ._ignored_devices_store import ignored_devices_store
from ._metadata_store import DeviceMetadataStore
from ._pending_keys_store import PendingKeysStore
from ._shared_sidecar import SharedSidecarClient
from ._state import DevicesState
from ._yaml_search_cache import YamlSearchCache
from .helpers import _build_address_cache_args, persist_if_unchanged, refuse_empty_write
from .import_upload import UploadTokens
from .metadata import DeviceMetadataBase
from .write_locks import yaml_lock_key

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager

    from ...device_builder import DeviceBuilder
    from ...models import AdoptableDevice, BoardCatalogEntry, FirmwareJob

_LOGGER = logging.getLogger(__name__)

# Keeps the fleet-wide build-tree walk out of the cold-start window
# where store loads and job restore need the disk.
_BUILD_SIZE_SWEEP_DELAY_SECONDS: float = 20.0

# Coalesces the refine burst's per-device scan changes into one MQTT
# reconcile per few seconds of landing parses.
_MQTT_RECONCILE_DEBOUNCE_SECONDS: float = 3.0


class DevicesController(  # noqa: PLR0904 (grandfathered; new public methods need a refactor first)
    DeviceMetadataBase,
):
    """Manage device configurations, file watching, and CLI operations."""

    def __init__(self, device_builder: DeviceBuilder) -> None:
        super().__init__(device_builder)
        self.state = DevicesState()
        # Capability tokens for the HTTP bundle-upload route.
        self.import_tokens = UploadTokens()
        # Unsubscribe handle for the firmware-job-completion listener
        # wired up in start(); held so stop() can detach cleanly.
        self._unsub_job_completed: Any = None
        # Guards poll() from re-arming a torn-down scanner during the shutdown drain.
        self._stopped = False
        # Pending post-flash version re-probe timers, keyed on
        # configuration so a re-flash cancels its predecessor; cancelled
        # en masse in stop().
        self._reprobe_timers: dict[str, asyncio.TimerHandle] = {}
        self._refine_task: asyncio.Task[None] | None = None
        # Debounced scan-change → MQTT reconcile nudge (see
        # ``schedule_mqtt_reconcile``).
        self._mqtt_reconcile_handle: asyncio.TimerHandle | None = None
        # A set: a fire can land while the previous reconcile is still
        # stopping monitors, and an overwritten ref would escape
        # ``stop()``'s drain.
        self._mqtt_reconcile_tasks: set[asyncio.Task[None]] = set()

        # Constructed before the scanner so the first
        # ``_resolve_device_metadata`` reads off the store.
        self._shutdown_callbacks: list[ShutdownCallback] = []
        self._metadata_store = DeviceMetadataStore(
            config_dir=self._db.settings.config_dir,
            data_dir=Path(CORE.data_dir),
            shutdown_register=self._shutdown_callbacks.append,
        )
        # HA-provisioned API keys for devices not yet adopted; consumed
        # by ``import_device`` so adoption doesn't mint a competing key.
        self._pending_keys = PendingKeysStore(
            data_dir=Path(CORE.data_dir),
            shutdown_register=self._shutdown_callbacks.append,
        )
        self._ignored_devices_store = ignored_devices_store(
            ignored_devices_storage_path(), shutdown_register=self._shutdown_callbacks.append
        )
        # Resolved here because ``CORE.data_dir`` stats the config dir;
        # the validate path reads it from the loop thread.
        self._packages_root = Path(CORE.data_dir) / "packages"
        self._shared_sidecar = SharedSidecarClient(self._db.settings.config_dir)

        # Per-file locks serialising a YAML write with its version-history
        # commit (see ``_persist_yaml_mutation``). One ``asyncio.Lock`` per
        # distinct filename written this process lifetime; never evicted —
        # popping on delete could desync a lock a concurrent save is
        # awaiting. Negligible in practice (a real fleet reuses filenames);
        # only churn through many unique names grows it.
        self._yaml_write_locks: dict[str, asyncio.Lock] = {}
        # One bundle import at a time, a second one refused: each holds its upload
        # buffer and a staging tree of up to the 500 MB extract cap until placed.
        self._bundle_import_lock = asyncio.Lock()

        # Background ``--only-generate`` bookkeeping. ``--only-generate``
        # validates a YAML and writes its ``StorageJSON`` without doing
        # a real build; we trigger it whenever a YAML is saved or seen
        # with no compile output. Three bounds stop us from spinning:
        #   * ``state.regen.pending`` — dedupes in-flight schedules.
        #   * the persisted failure stamp (mtime, wall clock, attempt
        #     count) — an escalating retry ladder resuming across
        #     restarts; a spent budget holds until edit or TTL expiry.
        #   * ``_regenerate_lock`` — serialises the actual subprocess.
        self._regenerate_lock = asyncio.Lock()

        # ``yaml/search`` per-file cache. The class owns its own
        # ``stat``-then-read flow + ``asyncio.Lock`` so the
        # bookkeeping doesn't sprawl across this controller. See
        # ``_yaml_search_cache.YamlSearchCache``.
        self._yaml_search_cache = YamlSearchCache()
        # Global search lock — ``yaml/search`` is I/O-bound (one
        # ``stat`` per device + reads on cache misses), so two
        # concurrent searches against the same fleet would just
        # double the disk pressure without helping latency. Serialise
        # to one in-flight call per controller; the frontend's
        # debounce + concurrency-of-1 gate keeps the queue depth low
        # in normal use, and a slow request from a stuck client
        # won't fan out to N parallel walks.
        self._yaml_search_lock = asyncio.Lock()

        self._scanner = DeviceScanner(
            config_dir=self._db.settings.config_dir,
            make_metadata_resolver=self._make_metadata_resolver,
            on_change=self._on_scan_change,
            derive_board_id=self._derive_board_id,
            get_staged_renames=self._get_staged_renames,
        )
        # Single-worker build-size refresher. Bulk operations
        # (clean / delete N devices in a row, fleet-wide startup
        # sweep) all funnel into one queue so repeated requests
        # for the same configuration coalesce and we never pile
        # up background tasks.
        self._build_size = BuildSizeRefresher(
            get_filenames=lambda: (d.configuration for d in self._get_devices()),
            get_metadata_snapshot=self._metadata_store.snapshot_all,
            persist_size=self._persist_build_size,
            # ``request`` (not ``reload``) so the build-size worker never
            # blocks on a deep parse (or the scanner lock) inside
            # ``on_refreshed``.
            on_refreshed=self._scanner.request,
            initial_sweep_delay=_BUILD_SIZE_SWEEP_DELAY_SECONDS,
        )
        # Build the state monitor first so the reachability tracker
        # can take its ``get_mdns_cache_info`` bound method directly
        # as the mDNS cache reader (no wrapper lambda — bound
        # methods already match the ``Callable[[str], MdnsCacheInfo
        # | None]`` shape). Wire the tracker back onto the monitor
        # after construction; the monitor only invokes
        # ``self._reachability`` at observation time so the
        # initial ``None`` is fine.
        self._state_monitor = DeviceStateMonitor(
            get_devices=self._get_devices,
            get_devices_by_name=self._scanner.get_by_name,
            on_state_change=self._on_state_change,
            on_ip_change=self._on_ip_change,
            on_source_change=self._on_source_change,
            on_version_change=self._on_version_change,
            on_config_hash_change=self._on_config_hash_change,
            on_api_encryption_change=self._on_api_encryption_change,
            on_mac_address_change=self._on_mac_address_change,
            on_network_change=self._on_network_change,
            on_importable_added=self._on_importable_added,
            on_importable_removed=self._on_importable_removed,
            is_ignored=self.state.ignored_devices.__contains__,
            presence=self._db.subscriber_presence,
            resolve_api_connection=self._resolve_device_api_connection,
            on_persisted_ip_invalidated=self._on_persisted_ip_invalidated,
            on_resolved_addresses_cleared=self._on_resolved_addresses_cleared,
            on_deployed_identity_live_change=self._on_deployed_identity_live_change,
            on_ota_signed_change=self._on_ota_signed_change,
        )
        # Per-signal freshness tracker (mDNS / ping / MQTT last-seen,
        # ping RTT) feeding the device drawer's Reachability section.
        # Lives here on the controller so the subscribe handler can
        # call ``snapshot()`` on demand; observations come in via the
        # state monitor.
        self._reachability = ReachabilityTracker(
            on_observation=self._on_reachability_observation,
            mdns_cache_reader=self._state_monitor.mdns.get_mdns_cache_info,
        )
        self._state_monitor.set_reachability(self._reachability)
        # MQTT routes its observations through the same state monitor so
        # source-priority is enforced in one place.
        self._mqtt_coordinator = DeviceMqttCoordinator(
            config_dir=self._db.settings.config_dir,
            get_devices=self._get_devices,
            on_state_change=lambda n, s: self._state_monitor.apply(n, s, "mqtt"),
            on_ip_change=self._state_monitor.apply_ip,
            presence=self._db.subscriber_presence,
            # The scanner owns all YAML parsing; an unresolvable broker
            # becomes a queued deep reload, never an in-coordinator parse.
            request_reload=self._scanner.request,
        )

    @property
    def zeroconf(self) -> AsyncEsphomeZeroconf | None:
        """
        The mDNS responder owned by the state monitor, or ``None``.

        Surfaced so the dashboard's own ``_esphomebuilder._tcp.local.``
        advertiser can reuse the existing instance instead of standing
        up a second responder. ``None`` when zeroconf failed to start —
        callers skip their advertise.
        """
        return self._state_monitor.mdns.zeroconf

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Initialise — load state, scan files, start mDNS + ping + MQTT discovery."""
        self._stopped = False
        self._mqtt_coordinator.resume()
        self.state.esphome_cmd = find_esphome_cmd()
        # Store seed + migrations + ignore-list are independent; all
        # must land before the scanner (the resolver reads off them).
        # TaskGroup so a failing leg cancels its siblings instead of
        # orphaning them past the aborted start.
        async with asyncio.TaskGroup() as group:
            group.create_task(self._metadata_store.async_load())
            group.create_task(self._pending_keys.async_load())
            group.create_task(self.migrate_board_id_user_set())
            group.create_task(self._load_ignored_devices())
        # Shallow seed; the refine task spawned below deep-reloads each
        # device off the startup critical path.
        await self._scanner.scan(shallow=True)
        self._scanner.start()
        _LOGGER.info("Devices controller started — %d devices loaded", len(self._scanner.devices))
        await self._state_monitor.start()
        await self._mqtt_coordinator.reconcile()
        self._unsub_job_completed = self._db.bus.add_listener(
            EventType.JOB_COMPLETED, self._on_firmware_job_completed
        )
        # Build-size worker — runs its own (delayed) initial fleet
        # sweep to pick up CLI-compile drift, then drains per-device
        # requests as they arrive from the job-completion hook.
        self._build_size.start()
        if self._scanner.devices:
            # Eager: the request loop runs to its ``wait_idle`` park
            # before ``start()`` returns, so the drain batch is fully
            # staged for coalescing.
            self._refine_task = create_logged_task(
                refine.refine_shallow_scan(self), name="Cold-start refine"
            )

    async def stop(self) -> None:
        """Stop background monitors so the process exits cleanly."""
        self._stopped = True
        if self._unsub_job_completed is not None:
            self._unsub_job_completed()
            self._unsub_job_completed = None
        self._cancel_reprobe_timers()
        # Idempotent with the pre-drain cancel in ``_stop_network``.
        self.state.regen.cancel_all_retry_timers()
        if self._mqtt_reconcile_handle is not None:
            self._mqtt_reconcile_handle.cancel()
            self._mqtt_reconcile_handle = None
        await drain_tasks(self._mqtt_reconcile_tasks, log_exceptions=True)
        self._mqtt_reconcile_tasks.clear()
        # Drain the refine before its scanner worker goes away.
        if self._refine_task is not None:
            await drain_tasks([self._refine_task], log_exceptions=True)
            self._refine_task = None
        # Build-size first: its drain's ``on_refreshed`` requests a
        # scanner reload, which a stopped worker would drop silently.
        await self._build_size.stop()
        await self._scanner.stop()
        await self._mqtt_coordinator.stop()
        await self._state_monitor.stop()
        state_callbacks.record_last_seen_on_stop(self)
        await drain_shutdown_callbacks(self._shutdown_callbacks)

    async def poll(self) -> None:
        """Poll for file changes; a no-op once stopped (don't re-arm during shutdown)."""
        if self._stopped:
            return
        await self._scanner.scan()
        await self._mqtt_coordinator.reconcile()

    def schedule_mqtt_reconcile(self) -> None:
        """Debounce an MQTT reconcile; scan changes with mqtt deltas coalesce into one pass."""
        if self._stopped or self._mqtt_reconcile_handle is not None:
            return

        def _fire() -> None:
            self._mqtt_reconcile_handle = None
            if self._stopped:
                return
            task = create_logged_task(
                self._mqtt_coordinator.reconcile(), name="MQTT reconcile nudge"
            )
            self._mqtt_reconcile_tasks.add(task)
            task.add_done_callback(self._mqtt_reconcile_tasks.discard)

        self._mqtt_reconcile_handle = asyncio.get_running_loop().call_later(
            _MQTT_RECONCILE_DEBOUNCE_SECONDS, _fire
        )

    def get_devices(self) -> list[Device]:
        """Snapshot of the currently-loaded devices."""
        return self._scanner.devices

    def get_by_configuration(self, configuration: str) -> Device | None:
        """Return the configured device for YAML filename *configuration*, or ``None``."""
        return self._scanner.get_by_configuration(configuration)

    def probe_reachability_if_unknown(self, configuration: str) -> None:
        """
        Nudge an immediate mDNS resolve + ICMP sweep for a device still UNKNOWN.

        Settled devices (ONLINE / OFFLINE) are left to the normal cadence;
        the probe exists so a caller about to act on reachability isn't
        stuck behind the sweep interval in the startup window.
        """
        device = self.get_by_configuration(configuration)
        if device is None or device.runtime_state.state is not DeviceState.UNKNOWN:
            return
        self._state_monitor.probe_reachability(device.name)

    async def reload_configuration(self, filename: str) -> bool:
        """
        Force-reload one device's state from disk and the metadata sidecar.

        Use after writing a sidecar field whose value isn't reflected
        in the YAML's mtime (labels, IP cache after restart-driven
        re-resolution, etc.) — the scanner's mtime-based cache would
        otherwise skip the file. Fires ``DEVICE_UPDATED`` via the
        scanner's existing scan-change pipeline when the reload
        changed the row. Returns ``True`` when the device exists and
        was reloaded.
        """
        return await self._scanner.reload(filename)

    def get_address_cache_args(self, configuration: str) -> list[str]:
        """
        Return ``--mdns/--dns-address-cache`` CLI args for *configuration*.

        Empty list when the device is unknown, known to load no
        OTA-capable integration, or has no cached IP available; an
        empty ``loaded_integrations`` counts as unknown, not no-OTA.
        """
        # Keyed on the YAML filename; the esphome name can differ from the stem.
        device = self.get_by_configuration(configuration)
        if device is None:
            return []
        # The CLI only consults the address cache from upload paths
        # that resolve via ``CORE.address_cache``. That used to be just
        # the Native API OTA client (``espota2``), but esphome/esphome#16207
        # added an HTTP OTA path through the ``web_server`` component
        # that goes through the same resolver. Either integration is
        # enough for the cache to be useful — passing the args to a
        # build that doesn't read them is harmless. Devices loading
        # neither (e.g. MQTT-only configs) flash via paths that don't
        # take a host/port at all, so the cache args are noise there.
        # An empty list is *unknown*, not known-no-OTA — StorageJSON
        # not read yet (never compiled, or the post-compile refresh
        # lost the race to the dependent upload) — so pass the args.
        loaded = device.loaded_integrations
        if loaded and "api" not in loaded and "web_server" not in loaded:
            return []
        return _build_address_cache_args(device, self._state_monitor, self._deployed_name(device))

    def get_ota_address_cache_args(self, configuration: str, port: str | None) -> list[str]:
        """Return cache args when ``port == "OTA"`` (or ``None`` for always-OTA flows)."""
        if port is not None and port != OTA_PORT:
            return []
        return self.get_address_cache_args(configuration)

    def is_thread_device(self, configuration: str) -> bool:
        """Whether *configuration*'s device loads ``openthread`` (per its last compile)."""
        device = self.get_by_configuration(configuration)
        return device is not None and "openthread" in device.loaded_integrations

    def set_queued_update(self, configuration: str) -> bool:
        """Arm *configuration*'s queued update; True when the flag flipped."""
        return self._set_queued_update(configuration, is_queued=True)

    def clear_queued_update(self, configuration: str) -> bool:
        """Disarm *configuration*'s queued update; True when the flag flipped."""
        return self._set_queued_update(configuration, is_queued=False)

    def _set_queued_update(self, configuration: str, *, is_queued: bool) -> bool:
        """Set a device's queued-update flag; persist + fire on change.

        Keyed on *configuration* — the unique per-device key — not the
        ``esphome.name`` fan-out the monitor's broadcast-driven fields
        use: a queued install is per-config, and only the compiled
        config should ever be armed. Not monitor-mediated for the same
        reason — no broadcast ever carries this flag.
        """
        device = self._scanner.get_by_configuration(configuration)
        if device is None or device.runtime_state.queued_update == is_queued:
            return False
        device.runtime_state.queued_update = is_queued
        self._metadata_store.update(device.configuration, queued_update=is_queued)
        self._fire_device_updated(device)
        return True

    # ------------------------------------------------------------------
    # API commands — listing
    # ------------------------------------------------------------------

    @api_command("devices/list")
    async def list_devices(self, **kwargs: Any) -> DevicesResponse:
        """List all configured and importable devices."""
        await self._scanner.scan()
        configured = self._scanner.devices
        configured_names = {d.name for d in configured}
        # ``import_result`` is already pre-filtered against configured
        # devices when the discovery callback fires; this guard catches
        # the race where a YAML appeared between the callback and this
        # listing.
        importable = [
            d for d in self.state.import_result.values() if d.name not in configured_names
        ]
        return DevicesResponse(configured=configured, importable=importable)

    @api_command("devices/get_states")
    async def get_device_states(self, **kwargs: Any) -> dict:
        """Get connectivity state for all devices."""
        return {d.configuration: d.runtime_state.state.value for d in self._scanner.devices}

    @api_command("yaml/search")
    async def search_yaml(
        self,
        *,
        query: str,
        max_results: int = 50,
        case_sensitive: bool = False,
        context_lines: int | None = None,
        **kwargs: Any,
    ) -> list[dict]:
        """Substring-search every configured device's raw YAML file."""
        return await search.search_yaml(
            self,
            query=query,
            max_results=max_results,
            case_sensitive=case_sensitive,
            context_lines=context_lines,
        )

    # ------------------------------------------------------------------
    # API commands — CRUD
    # ------------------------------------------------------------------

    @api_command("devices/create")
    async def create_device(
        self,
        *,
        name: str,
        friendly_name: str | None = None,
        board_id: str | None = None,
        ssid: str = "",
        psk: str = "",
        file_content: str | None = None,
        overwrite: bool = False,
        **kwargs: Any,
    ) -> WizardResponse:
        """Create a new device configuration."""
        return await mutations_create.create_device(
            self,
            name=name,
            friendly_name=friendly_name,
            board_id=board_id,
            ssid=ssid,
            psk=psk,
            file_content=file_content,
            overwrite=overwrite,
        )

    @api_command("devices/import_bundle_token")
    async def import_bundle_token(self, **kwargs: Any) -> dict[str, str]:
        """Mint a single-use token authorizing an HTTP bundle upload."""
        return {"token": self.import_tokens.create()}

    async def import_bundle(
        self,
        *,
        bundle_bytes: bytes | bytearray,
        overwrite: list[str] | None = None,
    ) -> ImportBundleResponse:
        """Import an ``esphome bundle`` archive uploaded over HTTP."""
        return await mutations_import_bundle.import_bundle(
            self,
            bundle_bytes=bundle_bytes,
            overwrite=overwrite,
        )

    @api_command("devices/update")
    async def update_device(
        self,
        *,
        configuration: str,
        friendly_name: str | None = None,
        comment: str | None = None,
        board_id: str | None = None,
        **kwargs: Any,
    ) -> UpdateDeviceResponse:
        """Update device metadata (sidecar JSON, not the YAML file)."""
        return await mutations_simple.update_device(
            self,
            configuration=configuration,
            friendly_name=friendly_name,
            comment=comment,
            board_id=board_id,
        )

    @api_command("devices/set_labels")
    async def set_labels(
        self,
        *,
        configuration: str,
        label_ids: list[str],
        **kwargs: Any,
    ) -> Device:
        """Replace this device's label assignments."""
        return await mutations_simple.set_labels(
            self, configuration=configuration, label_ids=label_ids
        )

    @api_command("devices/set_labels_bulk")
    async def set_labels_bulk(
        self, *, updates: list[dict[str, Any]], **kwargs: Any
    ) -> list[dict[str, Any]]:
        """Assign labels across multiple devices."""
        return await mutations_simple.set_labels_bulk(self, updates=updates)

    @api_command("devices/rename")
    async def rename_device(
        self,
        *,
        configuration: str,
        new_name: str,
        config_only: bool = False,
        new_friendly_name: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """
        Rename a device configuration.

        Default path queues a COMPILE + OTA rename chain (see ``rename_chain``).
        ``config_only`` rewrites the YAML + ``esphome.name`` without
        flashing; the caller uses it after the user confirms renaming
        an offline device. ``new_friendly_name`` retargets
        ``esphome.friendly_name`` in the same write.
        """
        return await mutations_simple.rename_device(
            self,
            configuration=configuration,
            new_name=new_name,
            config_only=config_only,
            new_friendly_name=new_friendly_name,
        )

    @api_command("devices/clone")
    async def clone_device(
        self,
        *,
        configuration: str,
        new_name: str,
        new_friendly_name: str | None = None,
        **kwargs: Any,
    ) -> dict[str, str]:
        """Duplicate an existing device YAML under a fresh hostname."""
        return await mutations_clone.clone_device(
            self,
            configuration=configuration,
            new_name=new_name,
            new_friendly_name=new_friendly_name,
        )

    @api_command("devices/edit_friendly_name")
    async def edit_friendly_name(
        self,
        *,
        configuration: str,
        new_friendly_name: str,
        **kwargs: Any,
    ) -> dict[str, str | bool]:
        """Rewrite ``esphome.friendly_name:`` in the device YAML."""
        return await mutations_simple.edit_friendly_name(
            self,
            configuration=configuration,
            new_friendly_name=new_friendly_name,
        )

    async def _yaml_content_for_create(
        self,
        name: str,
        friendly: str,
        board: BoardCatalogEntry | None,
        file_content: str | None,
        ssid: str,
        psk: str,
    ) -> tuple[str, mutations_yaml.CreateYamlSource]:
        """
        Build the YAML body for ``devices/create``, resolving Wi-Fi.

        Provided credentials are persisted to ``secrets.yaml`` (validated)
        and the config emits ``!secret`` — bare credentials are never
        written into the device YAML. A supplied *ssid* is an explicit "use
        Wi-Fi" intent, so it keeps the ``wifi:`` block even on an
        onboard-network board (no Ethernet auto-pull). An empty *ssid* reuses
        whatever ``secrets.yaml`` already holds and lets a networked board
        default to Ethernet (or a no-Wi-Fi board fall to the no-network stub).
        """
        wifi_secrets_available = True
        # A supplied ssid means "this device uses Wi-Fi": keep the wifi block
        # even on a board that would otherwise auto-pull onboard Ethernet.
        wifi_requested = False
        if file_content:
            pass  # user YAML written as-is; ssid/psk ignored
        elif ssid:
            # Persist the user's Wi-Fi to secrets.yaml and emit !secret rather
            # than inlining bare credentials into the device config. The write
            # must land *before* the caller validates the generated YAML —
            # validation runs ``esphome config``, which resolves
            # ``!secret wifi_ssid`` against the on-disk file. A later
            # generate/validate failure therefore leaves the secret persisted;
            # that's benign — ``wifi_ssid`` / ``wifi_password`` is a shared,
            # idempotent upsert (identical to ``config/set_wifi_credentials``)
            # that the next device reuses, not per-device state.
            await set_wifi_secrets(
                self._db.write_secrets_locked, self._db.settings.config_dir, ssid, psk
            )
            ssid, psk = "", ""  # force the !secret path in the generator
            wifi_requested = True
        else:
            secrets = await run_in_executor(read_secrets_yaml, self._db.settings.config_dir)
            wifi_secrets_available = wifi_secrets_defined(secrets)
            # A Wi-Fi-only board with no secrets would generate an unflashable
            # no-network stub (its api/ota/web_server defaults need a network).
            # Refuse cleanly instead of letting it surface as a generator bug.
            if not wifi_secrets_available and board is not None and board_requires_wifi(board):
                raise CommandError(
                    ErrorCode.INVALID_ARGS,
                    "This board connects over Wi-Fi; provide an SSID or set "
                    "Wi-Fi credentials first.",
                )
        return await mutations_yaml.yaml_content_for_create(
            name,
            friendly,
            board,
            file_content,
            ssid,
            psk,
            wifi_secrets_available=wifi_secrets_available,
            wifi_requested=wifi_requested,
            catalog=self._db.components,
        )

    async def _validate_rewritten_yaml_or_raise(
        self,
        configuration: str,
        content: str,
        *,
        action: str,
        on_failure: ErrorCode = ErrorCode.INVALID_ARGS,
        tolerate_unavailable: bool = False,
        timeout: float | None = None,
        packages_span: tuple[int, int] | None = None,
        failure_tail: str | None = None,
    ) -> mutations_yaml.ValidationVerdict:
        return await mutations_yaml.validate_rewritten_yaml_or_raise(
            self._db.editor,
            configuration,
            content,
            action=action,
            on_failure=on_failure,
            tolerate_unavailable=tolerate_unavailable,
            timeout=timeout,
            packages_span=packages_span,
            packages_root=self._packages_root,
            failure_tail=failure_tail,
            secrets_path=self._db.settings.config_dir / SECRETS_FILENAME,
        )

    @api_command("devices/delete")
    async def delete_device(self, *, configuration: str, **kwargs: Any) -> None:
        """Delete a device and all associated files."""
        await self._delete_single(configuration)
        await self._scanner.scan()

    @api_command("devices/archive")
    async def archive_device(self, *, configuration: str, **kwargs: Any) -> None:
        """Soft-delete a device — keep the YAML, wipe build artifacts.

        Moves the YAML to ``<config_dir>/archive/`` so the user
        can ``unarchive`` later. Build dir + StorageJSON sidecar
        are wiped (build artifacts go stale on archive). The
        device-metadata sidecar's volatile fields (``ip``,
        ``expected_config_hash``) are cleared but its stable
        identity fields (``board_id``, ``friendly_name``,
        ``comment``) survive so an unarchive of the same YAML
        restores the user-visible state unchanged — ``board_id``
        is the catalog → YAML match key. See ``_archive_single``
        for the full keep / clear rationale.
        """
        await self._archive_single(configuration)
        await self._scanner.scan()

    @api_command("devices/unarchive")
    async def unarchive_device(self, *, configuration: str, **kwargs: Any) -> None:
        """Restore an archived device's YAML to the configured config_dir.

        The scanner's next sweep picks the file up and fires
        ``DEVICE_ADDED`` so the dashboard's active list refreshes
        without a manual reload.
        """
        await self._unarchive_single(configuration)
        await self._scanner.scan()

    @api_command("devices/list_archived")
    async def list_archived(self, **kwargs: Any) -> list[dict[str, Any]]:
        """List archived devices with their parsed name / friendly_name / comment.

        Read-only — surfaces the contents of
        ``<config_dir>/archive/`` for the dashboard's "Show
        archived devices" toggle. Each entry carries enough info
        for the UI to render a row + Unarchive / Delete-permanently
        actions; full YAML / metadata is left on disk and is fetched
        on demand if the user opens one.
        """
        return await run_in_executor(self._list_archived_sync)

    @api_command("devices/delete_archived")
    async def delete_archived(self, *, configuration: str, **kwargs: Any) -> None:
        """Permanently delete an archived device's YAML.

        The companion to ``archive`` for the case where the user
        decided they really don't want this device back. Removes
        ``<config_dir>/archive/<configuration>``. The StorageJSON
        sidecar and device-metadata entry are usually already gone
        (``archive`` wipes them on the way in); this command also
        cleans up any orphan sidecars left over from legacy /
        pre-existing archives, but skips that cleanup if an active
        config of the same filename exists (its sidecars belong to
        the live device). Surfaces ``CommandError(NOT_FOUND)``
        when the archive entry is gone — symmetric with
        ``unarchive``.
        """
        await self._delete_archived_single(configuration)

    @api_command("devices/delete_bulk")
    async def delete_bulk(
        self, *, configurations: list[str], **kwargs: Any
    ) -> list[dict[str, Any]]:
        """
        Delete multiple devices at once.

        Returns one ``{configuration, success, error?}`` dict per device.
        """
        return await self._run_bulk_per_device(configurations, self._delete_single)

    @api_command("devices/archive_bulk")
    async def archive_bulk(
        self, *, configurations: list[str], **kwargs: Any
    ) -> list[dict[str, Any]]:
        """
        Archive multiple devices at once.

        Returns one ``{configuration, success, error?}`` dict per device.
        Mirrors ``delete_bulk`` so the frontend's bulk-archive flow can
        consume a single per-device result list instead of fanning out
        N separate ``devices/archive`` calls.
        """
        return await self._run_bulk_per_device(configurations, self._archive_single)

    async def _run_bulk_per_device(
        self,
        configurations: list[str],
        action: Callable[[str], Awaitable[None]],
    ) -> list[dict[str, Any]]:
        return await archive.run_bulk_per_device(self, configurations, action)

    @api_command("devices/get_config")
    async def get_config(self, *, configuration: str, **kwargs: Any) -> str:
        """Read device config YAML; a missing file is NOT_FOUND, not internal_error."""
        return await read_device_config_async(self._db.settings, configuration)

    @api_command("devices/update_config")
    async def update_config(
        self,
        *,
        configuration: str,
        content: str,
        allow_wipe: bool = False,
        expected: str | None = None,
        **kwargs: Any,
    ) -> None:
        """
        Write device config YAML.

        ``allow_wipe`` permits clearing secrets.yaml to empty; without it an
        empty secrets save is refused. An empty device YAML is always refused.
        With ``expected``, a device YAML is written only while it still holds
        that text (``PRECONDITION_FAILED`` otherwise); secrets.yaml refuses it.
        """
        if not isinstance(allow_wipe, bool):
            raise CommandError(ErrorCode.INVALID_ARGS, "allow_wipe must be a boolean")
        if expected is not None and not isinstance(expected, str):
            raise CommandError(ErrorCode.INVALID_ARGS, "expected must be a string")
        is_empty = not content.strip()
        if is_secrets_file(configuration):
            secrets_name = Path(configuration).name
            if expected is not None:
                msg = f"expected is not supported for {secrets_name}"
                raise CommandError(ErrorCode.INVALID_ARGS, msg)
            if is_empty and not allow_wipe:
                raise CommandError(
                    ErrorCode.INVALID_ARGS,
                    f"refusing to clear all secrets from {secrets_name} without "
                    "confirmation; pass allow_wipe to confirm",
                )
            settings = self._db.settings
            try:
                # rel_path resolves symlinks and the parse may read !include files: executor.
                await run_in_executor(
                    lambda: validate_secrets_content(content, settings.rel_path(configuration))
                )
            except SecretsContentError as err:
                raise CommandError(
                    ErrorCode.INVALID_ARGS,
                    f"refusing to save invalid {secrets_name}: {err}",
                ) from err

            async def _save_secrets() -> None:
                # Hold the shared lock so a whole-file save can't interleave with a
                # per-key config/set_secret. A full save still replaces the document
                # (last-write-wins by design); the lock only prevents torn writes.
                async with self._db.secrets_write_lock:
                    await self._persist_yaml_mutation(
                        configuration, content, message=f"Edit {configuration}"
                    )

            await run_to_completion(_save_secrets(), name=f"write {configuration}")
            return
        if is_empty:
            refuse_empty_write(configuration)
        message = f"Edit {configuration}"
        if expected is not None:
            await persist_if_unchanged(
                self, configuration, content, expected=expected, message=message
            )
            return
        # The whole save: a cancel must not stop it between the old YAML and the renamed one.
        await run_to_completion(
            rename_edits.save_device_yaml(self, configuration, content),
            name=f"write {configuration}",
        )

    async def _refuse_name_twin(self, configuration: str) -> None:
        """Refuse a write that creates a device file another device's name already has."""
        await run_in_executor(refuse_device_name_clash, self._db.settings.config_dir, configuration)

    async def apply_restored_yaml(
        self, configuration: str, content: str, *, restored_from: str
    ) -> None:
        """Write a version-history-restored YAML back to disk; recreates a deleted file."""
        await self._refuse_name_twin(configuration)

        def _recreate_folder() -> None:
            # A nested device's folder may have gone with it. ``rel_path`` refuses a path
            # outside the config dir, so only a folder inside it is (re)created.
            self._db.settings.rel_path(configuration).parent.mkdir(parents=True, exist_ok=True)

        await run_in_executor(_recreate_folder)
        await self._persist_yaml_mutation(
            configuration, content, message=f"Restore {configuration} to {restored_from}"
        )

    async def rewrite_yaml[T](
        self, configuration: str, rewrite: Callable[[str], tuple[str, T]], *, message: str
    ) -> T:
        """Read, rewrite and save a device *configuration* as one job under its write lock."""
        if is_secrets_file(configuration):
            raise CommandError(ErrorCode.INVALID_ARGS, f"{configuration} is not a device config")

        def _rewrite() -> T:
            path = self._db.settings.rel_path(configuration)
            new_text, result = rewrite(read_device_config(path, configuration))
            if not new_text.strip():
                refuse_empty_write(configuration)
            write_user_yaml(path, new_text)
            return result

        async def _locked() -> T:
            async with self._yaml_write_lock(configuration):
                result = await run_in_executor(_rewrite)
                await self._commit_history(configuration, message)
            self._after_yaml_write(configuration)
            return result

        return await run_to_completion(_locked(), name=f"rewrite {configuration}")

    def rename_swap(self, job: FirmwareJob) -> AbstractAsyncContextManager[None]:
        """Wrap the removal of a renamed device's old files; its edits are carried over first."""
        return rename_edits.rename_swap(self, job)

    def _schedule_storage_regenerate(self, configuration: str) -> None:
        storage_regen.schedule(self, configuration)

    async def _spawn_only_generate(self, configuration: str) -> str | None:
        return await storage_regen.spawn_only_generate(self, configuration)

    def _stamp_regen_failure(self, configuration: str, fingerprint: str) -> int:
        return storage_regen.stamp_failure(self, configuration, fingerprint)

    async def _finalize_regen_success(self, configuration: str, fingerprint: str) -> None:
        await storage_regen.finalize_success(self, configuration, fingerprint)

    @api_command("devices/get_encryption_key")
    async def get_encryption_key(self, *, configuration: str, **kwargs: Any) -> dict[str, str]:
        """Return the resolved encryption key (api, else esphome OTA) for *configuration*."""
        return await encryption_key_lookup.get_encryption_key(self, configuration)

    async def _resolve_device_api_connection(self, configuration: str) -> tuple[str, int]:
        """Native API (encryption key, port) for the state monitor's API info fallback."""
        return await encryption_key_lookup.get_api_connection(self, configuration)

    @api_command("devices/add_component")
    async def add_component(
        self,
        *,
        configuration: str,
        component_id: str,
        fields: dict[str, Any] | None = None,
        yaml: str | None = None,
        **kwargs: Any,
    ) -> AddComponentResponse:
        """Add a component block to a device YAML.

        Pass ``yaml`` to merge into the caller's unsaved editor draft and
        return the result without writing disk; the editor saves it later.
        Omit it to merge into the on-disk YAML and persist.
        """
        return await add_component.add_component(
            self,
            configuration=configuration,
            component_id=component_id,
            fields=fields,
            yaml=yaml,
        )

    @api_command("devices/import")
    async def import_device(
        self,
        *,
        name: str,
        project_name: str = "",
        package_import_url: str = "",
        friendly_name: str | None = None,
        encryption: str | None = None,
        **kwargs: Any,
    ) -> dict:
        """Import / adopt a discovered device."""
        return await importable.import_device(
            self,
            name=name,
            project_name=project_name,
            package_import_url=package_import_url,
            friendly_name=friendly_name,
            encryption=encryption,
        )

    @api_command("devices/ignore")
    async def toggle_ignore(self, *, name: str, ignore: bool = True, **kwargs: Any) -> None:
        """Mark a discovered device as ignored / visible in the import list."""
        await importable.toggle_ignore(self, name=name, ignore=ignore)

    async def set_encryption_key(self, *, name: str, key: str, mac: str = "") -> dict[str, Any]:
        """Apply an HA-provisioned API encryption key, or stash it for adoption."""
        # Whole handoff, so a cancel can't land the key but skip the pending-key bookkeeping.
        return await run_to_completion(
            encryption_key.set_encryption_key(self, name=name, key=key, mac=mac),
            name=f"encryption key handoff for {name}",
        )

    # ------------------------------------------------------------------
    # API commands — per-connection streams (validate, logs)
    # ------------------------------------------------------------------

    @api_command("devices/validate")
    async def validate_config(
        self,
        *,
        configuration: str,
        show_secrets: bool = False,
        client: Any = None,
        message_id: str = "",
        **kwargs: Any,
    ) -> None:
        """Validate a device YAML config; streams output per-connection."""
        await validate.validate_config(
            self,
            configuration=configuration,
            show_secrets=show_secrets,
            client=client,
            message_id=message_id,
        )

    @api_command("devices/logs")
    async def stream_logs(
        self,
        *,
        configuration: str,
        port: str = "",
        no_states: bool = False,
        client: Any = None,
        message_id: str = "",
        **kwargs: Any,
    ) -> None:
        """Stream live device logs. Per-connection, not queued."""
        await logs.stream_logs(
            self,
            configuration=configuration,
            port=port,
            no_states=no_states,
            client=client,
            message_id=message_id,
        )

    @api_command("devices/decode_backtrace")
    async def decode_backtrace(
        self, *, configuration: str, lines: list[str], **kwargs: Any
    ) -> dict[str, Any]:
        """Decode crash-region log *lines* against *configuration*'s local build."""
        return await backtrace.decode_backtrace(self, configuration, lines)

    @api_command("devices/stop_stream")
    async def stop_stream(
        self,
        *,
        stream_id: str,
        client: Any = None,
        **kwargs: Any,
    ) -> dict:
        """Cancel a streaming command on this connection."""
        return logs.stop_stream(client, stream_id)

    @api_command("devices/subscribe_reachability")
    async def subscribe_reachability(
        self,
        *,
        device_name: str,
        client: Any = None,
        message_id: str = "",
        **kwargs: Any,
    ) -> None:
        """
        Stream per-signal reachability for a single device.

        Drawer-only: while the device drawer is open the frontend
        opens this stream so it can show "mDNS heard 12s ago, ping
        47s ago, MQTT 2 min ago, RTT 4 ms" without bloating the
        broadcast ``subscribe_events`` channel for every other
        connected client. Pair with ``devices/stop_stream`` (or a
        WS disconnect) to unsubscribe.
        """
        await reachability.subscribe(
            self, device_name=device_name, client=client, message_id=message_id
        )

    @api_command("devices/troubleshoot")
    async def troubleshoot_device(
        self, *, configuration: str, **kwargs: Any
    ) -> DeviceTroubleshootResult:
        """
        Probe DNS, mDNS, and ICMP for one device on demand.

        A completed ping applies its verdict through the normal ping source.
        """
        return await troubleshoot.run(self, configuration)

    async def _reachability_refresh_loop(self, device_name: str) -> None:
        await reachability.refresh_loop(self, device_name)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _get_devices(self) -> list[Device]:
        """Bridge for the state monitor (``self._scanner.devices`` is a property)."""
        return self._scanner.devices

    def _get_staged_renames(self) -> Mapping[str, str]:
        """Map new YAML to old YAML for every rename still in flight."""
        firmware = self._db.firmware
        return firmware.state.staged_renames if firmware is not None else {}

    def _fire_device_updated(self, device: Device) -> None:
        """Broadcast ``DEVICE_UPDATED`` for *device* on the event bus."""
        self._db.bus.fire(EventType.DEVICE_UPDATED, DeviceEventData(device=device))

    @staticmethod
    async def _write_yaml_atomic_async(path: Path, content: str) -> None:
        """Atomically write *content* to *path* off the executor.

        Use this for any user-editable YAML write so a mid-write
        crash can't leave the file empty or half-written;
        ``Path.write_text`` truncates before writing and isn't
        safe for those paths. An existing file's mode survives the
        rewrite (an operator-tightened ``secrets.yaml`` stays 0600).
        """
        await run_in_executor(write_user_yaml, path, content)

    async def _persist_yaml_mutation(
        self, configuration: str, content: str, *, message: str | None = None
    ) -> None:
        """
        Atomically write *content*, commit it to history, then reload.

        The write and the inline version-history commit are serialised
        per file: ``commit_paths`` stages whatever is on disk, so a
        concurrent writer to the same *configuration* must not slip
        between this write and its commit and win the history slot. The
        commit is awaited (not fire-and-forget) so the content is
        captured before the next save can overwrite it.
        """

        async def _locked() -> None:
            async with self._yaml_write_lock(configuration):
                # ``rel_path`` resolves symlinks (blocking) - executor.
                path = await run_in_executor(self._db.settings.rel_path, configuration)
                await self._write_yaml_atomic_async(path, content)
                await self._commit_history(configuration, message or f"Update {configuration}")
            self._after_yaml_write(configuration)

        await run_to_completion(_locked(), name=f"write {configuration}")

    def _after_yaml_write(self, configuration: str) -> None:
        """Drop the editor caches and reload *configuration* after a write."""
        # A write here (device YAML, or the whole-file secrets.yaml editor)
        # can change what any open editor's lint resolves; clear the caches
        # so the next validate re-reads disk instead of the stale result.
        self._db.invalidate_editor_cache()
        self._scanner.request(configuration)
        # Mirrors the upstream dashboard's
        # ``async_schedule_storage_json_update``; without it
        # ``loaded_integrations`` stays at its pre-write state.
        self._schedule_storage_regenerate(configuration)

    def _yaml_write_lock(self, configuration: str) -> asyncio.Lock:
        """Return the per-file lock guarding a YAML write + its history commit."""
        key = yaml_lock_key(configuration)
        lock = self._yaml_write_locks.get(key)
        if lock is None:
            lock = self._yaml_write_locks[key] = asyncio.Lock()
        return lock

    async def _commit_history(self, configuration: str, message: str) -> None:
        """
        Record *configuration* in version history; swallow genuine git errors.

        A git/subprocess failure keeps a hiccup from breaking the user's
        save (recoverable history gap for this one save); a programming
        bug propagates rather than being mislabelled as a git failure.
        Does **not** itself take the per-file ``_yaml_write_lock``; callers
        needing write+commit atomicity (editor save, delete, archive) hold
        it across this call so same-config commits can't interleave.
        """
        version_history = self._db.version_history
        if version_history is None:
            return
        try:
            await version_history.record_configuration(configuration, message)
        except GIT_COMMIT_ERRORS:
            # Leave any queued catch-all entry in place so the debounced
            # flush still records this save's content (generic message).
            _LOGGER.exception("Version-history commit failed for %s", configuration)
            return
        # Committed with the rich message; drop a now-redundant queued
        # catch-all entry so its generic message can't supersede it.
        version_history.discard_pending(configuration)

    async def _register_new_device(
        self,
        configuration: str,
        commit_message: str,
        *,
        board_id: str | None = None,
        clear_metadata: bool = True,
    ) -> None:
        """
        Make a freshly written config visible: reset metadata, commit, scan.

        ``clear_metadata=False`` keeps an overwritten device's labels / comment /
        board_id; *board_id* is persisted as user-chosen. The scan's ADDED handler
        probes the device (callers must not double-probe); a scan I/O failure is logged.
        """
        if clear_metadata:
            await self._delete_device_metadata(configuration)
        if board_id:
            await self._persist_device_metadata_async(
                configuration, board_id=board_id, board_id_user_set=True
            )
        await self._commit_history(configuration, commit_message)
        try:
            await self._scanner.scan()
        except OSError:
            _LOGGER.exception("Scan after writing %s failed", configuration)

    async def _load_ignored_devices(self) -> None:
        """Seed ``state.ignored_devices`` from disk, in place."""
        if (names := await self._ignored_devices_store.async_load()) is not None:
            self.state.ignored_devices.clear()
            self.state.ignored_devices.update(names)

    def _schedule_ignored_devices_save(self) -> None:
        self._ignored_devices_store.async_delay_save(
            lambda: set(self.state.ignored_devices), delay=_IGNORED_DEVICES_SAVE_DELAY
        )

    def _on_scan_change(
        self, kind: ScanChange, device: Device, previous: Device | None = None
    ) -> None:
        scan_change.on_scan_change(self, kind, device, previous)

    def _devices_by_name(self, name: str) -> list[Device]:
        """Every configured device whose ``name`` field matches ``name``.

        Two YAML files can ship the same ``name:`` value (e.g.
        ``foo.yaml`` and ``foo (1).yaml`` both pointing at
        ``foo.local``). They share a single mDNS service announcement,
        so any state / IP / version / config-hash / api-encryption
        observation needs to fan out to every matching device or the
        non-canonical copy stays stuck at "Unknown" while its sibling
        shows online. Reads the scanner's name-keyed index for an
        O(1) lookup.
        """
        return self._scanner.get_by_name(name)

    def _build_reachability_snapshot(self, name: str) -> DeviceReachabilityData | None:
        return reachability.build_snapshot(self, name)

    def _on_reachability_observation(self, name: str) -> None:
        state_callbacks.record_last_seen(self, name)
        reachability.on_observation(self, name)

    def get_reachability_snapshot(self, name: str) -> DeviceReachabilityData | None:
        """Return the current reachability snapshot for *name*, or ``None``.

        Public so the WS ``devices/subscribe_reachability`` handler can
        seed its initial event without going through the bus. Returns
        ``None`` when no configured device matches *name* (the
        subscription handler maps that to a NOT_FOUND error).
        """
        return reachability.build_snapshot(self, name)

    async def refresh_device_mdns(self, name: str) -> None:
        """Force-refresh a device's mDNS A record. No-op if zeroconf is down."""
        await reachability.refresh_device_mdns(self, name)

    def _on_state_change(self, name: str, state: DeviceState, source: str) -> None:
        state_callbacks.on_state_change(self, name, state, source)

    def _on_ip_change(self, name: str, ip: str, addresses: list[str]) -> None:
        state_callbacks.on_ip_change(self, name, ip, addresses)

    def _on_resolved_addresses_cleared(self, name: str) -> None:
        state_callbacks.on_resolved_addresses_cleared(self, name)

    def _on_persisted_ip_invalidated(self, name: str, stale_ip: str) -> None:
        state_callbacks.on_persisted_ip_invalidated(self, name, stale_ip)

    def _on_source_change(self, name: str, source: ReachabilitySource) -> None:
        state_callbacks.on_source_change(self, name, source)

    def _on_deployed_identity_live_change(self, name: str, *, live: bool) -> None:
        state_callbacks.on_deployed_identity_live_change(self, name, live=live)

    def _on_ota_signed_change(self, name: str, *, signed: bool) -> None:
        state_callbacks.on_ota_signed_change(self, name, signed=signed)

    def _on_version_change(self, name: str, version: str) -> None:
        state_callbacks.on_version_change(self, name, version)

    def _on_mac_address_change(self, name: str, mac: str) -> None:
        state_callbacks.on_mac_address_change(self, name, mac)

    def _on_api_encryption_change(self, name: str, encryption: str) -> None:
        state_callbacks.on_api_encryption_change(self, name, encryption)

    def _on_config_hash_change(self, name: str, config_hash: str) -> None:
        state_callbacks.on_config_hash_change(self, name, config_hash)

    def _on_network_change(self, name: str, network: str) -> None:
        state_callbacks.on_network_change(self, name, network)

    def _on_importable_added(self, device: AdoptableDevice) -> None:
        importable.on_importable_added(self, device)

    def _on_importable_removed(self, name: str) -> None:
        importable.on_importable_removed(self, name)

    def get_importable_devices(self) -> list[AdoptableDevice]:
        """Snapshot of the current importable list (used for ``initial_state``)."""
        return importable.get_importable_devices(self)

    def _on_firmware_job_completed(self, event: Event[JobLifecycleData]) -> None:
        firmware_sync.on_job_completed(self, event)

    async def _refresh_after_firmware_job(
        self, configuration: str, *, recompute_hash: bool, flashed: bool
    ) -> None:
        await firmware_sync.refresh_after_job(
            self, configuration, recompute_hash=recompute_hash, flashed=flashed
        )

    async def _persist_expected_config_hash(self, configuration: str) -> None:
        await firmware_sync.persist_expected_config_hash(self, configuration)

    async def _sync_deployed_state_after_flash(self, configuration: str) -> None:
        await firmware_sync.sync_deployed_state_after_flash(self, configuration)

    def _schedule_version_reprobe(self, configuration: str) -> None:
        firmware_sync.schedule_version_reprobe(self, configuration)

    def _cancel_reprobe_timers(self) -> None:
        """Cancel any pending post-flash re-probe timers."""
        for handle in self._reprobe_timers.values():
            handle.cancel()
        self._reprobe_timers.clear()

    def _persist_build_size(self, configuration: str, result: BuildSizeRefreshResult) -> None:
        """Merge a fresh build-size triple into the metadata store."""
        self._metadata_store.update(
            configuration,
            build_size_bytes=result.size_bytes,
            build_size_dir_mtime=result.signal.dir_mtime,
            build_size_info_mtime=result.signal.info_mtime,
        )

    async def _archive_single(self, configuration: str) -> None:
        await archive.archive_single(self, configuration)

    async def _unarchive_single(self, configuration: str) -> None:
        await archive.unarchive_single(self, configuration)

    def _list_archived_sync(self) -> list[dict[str, Any]]:
        return archive.list_archived_sync(self)

    async def _delete_archived_single(self, configuration: str) -> None:
        await archive.delete_archived_single(self, configuration)

    async def _delete_single(self, configuration: str) -> None:
        await archive.delete_single(self, configuration)

    async def _stream_subprocess(
        self,
        cmd: list[str],
        client: Any,
        message_id: str,
        *,
        line_transform: Callable[[str], str] | None = None,
        slot: asyncio.Semaphore | None = None,
        slot_timeout: float | None = None,
        idle_timeout: float | None = None,
    ) -> None:
        await logs.stream_subprocess(
            cmd,
            client,
            message_id,
            line_transform=line_transform,
            slot=slot,
            slot_timeout=slot_timeout,
            idle_timeout=idle_timeout,
        )

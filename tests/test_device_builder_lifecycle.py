"""End-to-end smoke test for ``DeviceBuilder`` start / stop.

Catches controller-wiring regressions that the per-controller
test files miss: a new controller added to ``__init__`` but not
to ``start()``'s init list, or omitted from the
``collect_api_commands`` loop, would silently lose its api
commands without breaking any narrower test.

These tests instantiate a real ``DeviceBuilder`` against a
``tmp_path`` config dir and run ``start`` + ``stop``. The three
network-touching surfaces (firmware's ``_verify_esphome_importable``
subprocess, devices' state-monitor zeroconf browser, MQTT
coordinator's broker connect) are patched out so the test stays
hermetic; everything else runs end-to-end including catalog
loads and the command-handler registration walk.
"""

from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from esphome_device_builder.api.ws import close_active_websockets
from esphome_device_builder.controllers.components import ComponentCatalog
from esphome_device_builder.controllers.firmware_repository import FirmwareRepositoryController
from esphome_device_builder.device_builder import DeviceBuilder
from esphome_device_builder.helpers.api import collect_api_commands
from esphome_device_builder.helpers.orphan_reaper import OrphanReaperLoop

from .conftest import MakeSettingsFactory

# ---------------------------------------------------------------------------
# Pre-start state
# ---------------------------------------------------------------------------


def test_init_leaves_controllers_unset(make_settings: MakeSettingsFactory) -> None:
    """``DeviceBuilder()`` instantiates with controllers ``None`` until ``start()``.

    Pin the documented "controllers populated in start()" contract
    so a refactor that eagerly constructs them in ``__init__``
    surfaces here — eager construction would mean a missed
    ``settings`` dependency wouldn't crash until first command
    instead of at construction time, which is a worse failure mode.
    """
    db = DeviceBuilder(make_settings(with_core_path=True))

    assert db.auth is None
    assert db.boards is None
    assert db.components is None
    assert db.config is None
    assert db.devices is None
    assert db.automations is None
    assert db.firmware is None
    assert db.firmware_repository is None
    assert db.editor is None
    assert db.command_handlers == {}
    assert db.loop is None
    # Pool eagerly constructed so probes pre-start see it.
    assert db._executor is not None


def test_invalidate_editor_cache_noop_before_start(
    make_settings: MakeSettingsFactory,
) -> None:
    """The helper is a no-op while ``editor`` is unset (pre-start)."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    assert db.editor is None
    db.invalidate_editor_cache()  # must not raise


def test_invalidate_editor_cache_delegates_to_editor(
    make_settings: MakeSettingsFactory,
) -> None:
    """Once ``editor`` exists, the helper clears its cache."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    calls = 0

    class _Editor:
        def invalidate_cache(self) -> None:
            nonlocal calls
            calls += 1

    db.editor = _Editor()  # type: ignore[assignment]
    db.invalidate_editor_cache()
    assert calls == 1


async def test_write_secrets_locked_runs_fn_then_invalidates(
    make_settings: MakeSettingsFactory,
) -> None:
    """The wrapper runs the mutator under the lock, returns it, and drops the cache."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    invalidations = 0

    class _Editor:
        def invalidate_cache(self) -> None:
            nonlocal invalidations
            invalidations += 1

    db.editor = _Editor()  # type: ignore[assignment]

    def _mutator(a: int, b: int) -> int:
        return a + b

    result = await db.write_secrets_locked(_mutator, 2, 3)
    assert result == 5
    assert invalidations == 1


# ---------------------------------------------------------------------------
# start()
# ---------------------------------------------------------------------------


async def test_start_initialises_all_controllers(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """``start()`` populates every controller attr.

    A new controller added to ``__init__`` (the documented
    ``None``-defaults) but missed in ``start()`` would silently
    leave that attr as ``None`` — and any code path that reaches
    for it later crashes with ``AttributeError`` on a
    ``NoneType``. Pin the full set so the regression class can't
    hide.
    """
    db = DeviceBuilder(make_settings(with_core_path=True))
    try:
        await db.start()

        assert db.loop is not None
        assert db.auth is not None
        assert db.boards is not None
        assert db.components is not None
        assert db.config is not None
        assert db.devices is not None
        assert db.automations is not None
        assert db.firmware is not None
        assert db.firmware_repository is not None
        assert db.editor is not None
    finally:
        await db.stop()


async def test_firmware_repository_startup_hook_keeps_listener_running(
    make_settings: MakeSettingsFactory,
) -> None:
    db = DeviceBuilder(make_settings(with_core_path=True))
    db.config = MagicMock()
    db.config.prefs.snapshot.return_value.firmware_repository_access_enabled = False
    db.config.prefs.snapshot.return_value.firmware_repository_allow_unauthenticated = True
    repository = MagicMock()
    repository.start = AsyncMock()
    repository.stop = AsyncMock()
    db.firmware_repository = repository

    await db._start_firmware_repository_site(MagicMock())

    repository.start.assert_awaited_once_with(access_enabled=False, allow_unauthenticated=True)
    repository.stop.assert_not_awaited()
    db._executor.shutdown(wait=True)
    db._executor = None


@pytest.mark.parametrize("index_loaded", [False, True])
async def test_firmware_repository_startup_failure_does_not_stop_dashboard(
    make_settings: MakeSettingsFactory, index_loaded: bool
) -> None:
    db = DeviceBuilder(make_settings(with_core_path=True))
    repository = FirmwareRepositoryController(db)
    repository._index_loaded = index_loaded
    repository.start = AsyncMock(side_effect=OSError("startup failed"))
    db.firmware_repository = repository
    db.command_handlers.update(collect_api_commands(repository))

    try:
        await db._start_firmware_repository_site(MagicMock())

        assert (db.firmware_repository is repository) is index_loaded
        assert ("firmware_repository/save" in db.command_handlers) is index_loaded
    finally:
        db._executor.shutdown(wait=True)
        db._executor = None


async def test_corrupt_firmware_repository_is_disabled_without_overwriting_index(
    make_settings: MakeSettingsFactory,
) -> None:
    db = DeviceBuilder(make_settings(with_core_path=True))
    repository = FirmwareRepositoryController(db)
    repository.root.mkdir(parents=True, exist_ok=True)
    index = repository.root / "repository.json"
    index.write_text("{invalid", encoding="utf-8")
    db.firmware_repository = repository
    db.command_handlers.update(collect_api_commands(repository))

    try:
        await db._start_firmware_repository_site(MagicMock())

        assert db.firmware_repository is None
        assert "firmware_repository/save" not in db.command_handlers
        assert index.read_text(encoding="utf-8") == "{invalid"
    finally:
        db._executor.shutdown(wait=True)
        db._executor = None


async def test_firmware_repository_bind_failure_keeps_repository_available(
    make_settings: MakeSettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = DeviceBuilder(make_settings(with_core_path=True))
    db.config = MagicMock()
    db.config.prefs.snapshot.return_value.firmware_repository_access_enabled = True
    db.config.prefs.snapshot.return_value.firmware_repository_allow_unauthenticated = True
    repository = FirmwareRepositoryController(db)
    monkeypatch.setattr(
        repository, "_start_public_listener", AsyncMock(side_effect=OSError("bind"))
    )
    db.firmware_repository = repository
    db.command_handlers.update(collect_api_commands(repository))

    try:
        await db._start_firmware_repository_site(MagicMock())

        assert db.firmware_repository is repository
        assert repository._index_loaded
        assert "firmware_repository/save" in db.command_handlers
        assert repository._runner is None
    finally:
        db._executor.shutdown(wait=True)
        db._executor = None


async def test_start_registers_command_handlers_from_every_controller(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """``command_handlers`` includes one entry per controller's @api_command set.

    Pin a sample of well-known commands rather than the full
    inventory (which churns with every feature add) — enough to
    catch a refactor that dropped a controller from the
    ``collect_api_commands`` loop.
    """
    db = DeviceBuilder(make_settings(with_core_path=True))
    try:
        await db.start()

        # Sample one command per controller. If the loop ever skipped
        # a controller these would fail.
        assert "auth/login" in db.command_handlers  # AuthController
        assert "boards/get_boards" in db.command_handlers  # BoardCatalog
        assert "components/get_components" in db.command_handlers  # ComponentCatalog
        assert "config/version" in db.command_handlers  # ConfigController
        assert "config/list_firmware_repository_tokens" in db.command_handlers
        assert "config/add_firmware_repository_token" in db.command_handlers
        assert "config/delete_firmware_repository_token" in db.command_handlers
        assert "devices/list" in db.command_handlers  # DevicesController
        assert "firmware/compile" in db.command_handlers  # FirmwareController
        assert "firmware/analyze_memory" in db.command_handlers
        assert "firmware_repository/list" in db.command_handlers
        assert "firmware_repository/save" in db.command_handlers
        assert "firmware_repository/publish" in db.command_handlers
        assert "firmware_repository/delete" in db.command_handlers
        assert "editor/validate_yaml" in db.command_handlers  # EditorController

        # Built-in commands wired post-loop.
        assert "ping" in db.command_handlers
        assert "subscribe_events" in db.command_handlers
        # ``auth`` is an alias of ``auth/login`` so both forms work on the wire.
        assert db.command_handlers["auth"] is db.command_handlers["auth/login"]
    finally:
        await db.stop()


async def test_start_spawns_background_polling_task(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """``_bg_task`` is created and live after ``start``.

    ``DeviceBuilder.poll`` calls into ``DevicesController.poll``
    every ``_BG_POLL_INTERVAL_SECONDS`` to pick up file-watcher
    misses; if ``start()`` ever forgot to spawn the task the
    dashboard would silently stop seeing scan changes.
    """
    db = DeviceBuilder(make_settings(with_core_path=True))
    try:
        await db.start()

        assert db._bg_task is not None
        assert not db._bg_task.done()
    finally:
        await db.stop()


async def test_start_spawns_orphan_reaper_when_pid1(
    make_settings: MakeSettingsFactory,
    _hermetic_lifecycle: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The orphan-reaper loop runs as a tracked background task when the PID-1 gate opens."""
    started = asyncio.Event()

    async def _fake_run(self: OrphanReaperLoop) -> None:
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("esphome_device_builder.device_builder.should_reap_orphans", lambda: True)
    monkeypatch.setattr(OrphanReaperLoop, "run", _fake_run)
    db = DeviceBuilder(make_settings(with_core_path=True))
    try:
        await db.start()
        await asyncio.wait_for(started.wait(), timeout=5)
    finally:
        await db.stop()


def test_print_banner_hook_notifies_serving_and_prints(
    make_settings: MakeSettingsFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    """The ``run_app`` print hook opens the serving gate and keeps the banner."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    assert not db._serving_event.is_set()
    db._print_banner_and_notify_serving("======== Running on http://0.0.0.0:6052 ========")
    assert db._serving_event.is_set()
    assert "Running on" in capsys.readouterr().out


async def test_advertise_task_starts_discovery_after_register(
    make_settings: MakeSettingsFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chained startup task registers the advertise before the peer browse."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    db.loop = asyncio.get_running_loop()
    order: list[str] = []

    advertiser = MagicMock()

    async def _register(_zeroconf: object) -> None:
        order.append("register")

    advertiser.register = _register
    advertiser.refresh = AsyncMock()
    db._dashboard_advertiser = advertiser
    db.remote_build_offloader = MagicMock()
    monkeypatch.setattr(
        "esphome_device_builder.device_builder.start_peer_discovery",
        lambda _offloader: order.append("discovery"),
    )

    db.notify_serving()
    await db._post_serving_startup(MagicMock())
    assert order == ["register", "discovery"]


async def test_forgotten_serving_gate_warns_and_advertises_anyway(
    make_settings: MakeSettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A never-opened serving gate self-reports and still runs the chain."""
    monkeypatch.setattr("esphome_device_builder.device_builder._SERVING_GATE_TIMEOUT_SECONDS", 0.01)
    db = DeviceBuilder(make_settings(with_core_path=True))
    db.loop = asyncio.get_running_loop()
    db.remote_build_offloader = MagicMock()
    calls: list[object] = []
    monkeypatch.setattr(
        "esphome_device_builder.device_builder.start_peer_discovery",
        calls.append,
    )

    with caplog.at_level(logging.WARNING, logger="esphome_device_builder.device_builder"):
        await db._post_serving_startup(None)

    assert calls == [db.remote_build_offloader]
    assert any("Serving gate never opened" in rec.getMessage() for rec in caplog.records)


async def test_featured_prewarm_failure_is_logged(
    make_settings: MakeSettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising pre-warm surfaces in the log instead of vanishing with the task."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    db.components = MagicMock()
    db.components.ensure_featured_registry = AsyncMock(side_effect=RuntimeError("index exploded"))

    with caplog.at_level(logging.ERROR, logger="esphome_device_builder.device_builder"):
        await db._prewarm_featured_registry()

    assert any("pre-warm failed" in rec.getMessage() for rec in caplog.records)


async def test_advertise_failure_still_starts_discovery(
    make_settings: MakeSettingsFactory,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A raising register logs and the peer browse still starts."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    db.loop = asyncio.get_running_loop()

    advertiser = MagicMock()
    advertiser.register = AsyncMock(side_effect=RuntimeError("ifaddr exploded"))
    db._dashboard_advertiser = advertiser
    db.remote_build_offloader = MagicMock()
    calls: list[object] = []
    monkeypatch.setattr(
        "esphome_device_builder.device_builder.start_peer_discovery",
        calls.append,
    )

    db.notify_serving()
    with caplog.at_level(logging.ERROR, logger="esphome_device_builder.device_builder"):
        await db._post_serving_startup(MagicMock())

    assert calls == [db.remote_build_offloader]
    assert any("advertise failed" in rec.getMessage() for rec in caplog.records)


async def test_start_schedules_advertise_and_discovery_task(
    make_settings: MakeSettingsFactory,
    _hermetic_lifecycle: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``start()`` parks the advertise + browse chain until ``notify_serving``."""
    calls: list[object] = []
    monkeypatch.setattr(
        "esphome_device_builder.device_builder.start_peer_discovery",
        calls.append,
    )
    prewarm = AsyncMock()
    monkeypatch.setattr(ComponentCatalog, "ensure_featured_registry", prewarm)
    db = DeviceBuilder(make_settings(with_core_path=True))
    try:
        await db.start()
        task = db._advertise_task
        assert task is not None
        assert not task.done()
        assert calls == []
        prewarm.assert_not_called()

        db.notify_serving()
        await asyncio.wait_for(task, timeout=5)
        # No advertiser (zeroconf is None under the hermetic fixture),
        # so the chain goes straight to the peer browse.
        assert calls == [db.remote_build_offloader]
        # The chain scheduled the featured pre-warm as a sibling task.
        assert prewarm.call_count == 1
    finally:
        await db.stop()


async def test_background_poll_skips_when_no_subscribers(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """The background loop parks at ``wait_for_subscriber`` until a client connects.

    Polling for filesystem drift is cheap-but-not-free
    (``DeviceScanner._build_cache_keys`` walks the config dir and
    stats every YAML on every tick) and the only consumer of the
    refreshed state is the dashboard UI. With no WS subscriber
    attached, no UI is showing the device list, so the work is
    pure idle CPU. Pin that the gate keeps ``DevicesController.poll``
    asleep across the steady-state interval so a regression that
    drops the gate (or wires the wrong presence object) surfaces
    here instead of in a customer's flame graph.
    """
    db = DeviceBuilder(make_settings(with_core_path=True))
    try:
        await db.start()
        # ``DevicesController.poll`` is what the loop calls under the
        # gate. Wrap it to fire an Event so the test can ``await``
        # the wakeup deterministically instead of busy-looping over
        # ``asyncio.sleep(0)`` and hoping enough turns drain.
        polled = asyncio.Event()
        poll_calls = 0

        async def _counting_poll() -> None:
            nonlocal poll_calls
            poll_calls += 1
            polled.set()

        db.devices.poll = _counting_poll  # type: ignore[method-assign]

        # No subscribers attached: ``polled`` should NOT fire.
        # ``wait_for`` with a tiny timeout is the deterministic
        # negative-case shape — if the gate were broken and the
        # poll fired, the event would set, ``wait_for`` would
        # return, and the assertion below would catch it.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(polled.wait(), timeout=0.05)
        assert poll_calls == 0, (
            f"poll fired {poll_calls} times with no subscribers; gate isn't holding"
        )

        # 0→1 transition wakes the loop. Same ``subscriber()`` ctx
        # manager the WS handler uses — entering opens the gate and
        # ``wait_for_subscriber`` returns, letting the loop call
        # ``poll`` exactly once before parking on the interval wait.
        with db.subscriber_presence.subscriber():
            await asyncio.wait_for(polled.wait(), timeout=1.0)
        assert poll_calls >= 1
    finally:
        await db.stop()


async def test_stop_detaches_background_poll_wake_callback(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """stop() removes the poll loop's wake callback so restarts can't accumulate them."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    try:
        await db.start()
        assert db._bg_poll is not None
        wake = db._bg_poll._wake.set
        assert wake in db.subscriber_presence._subscriber_callbacks
    finally:
        await db.stop()
    assert wake not in db.subscriber_presence._subscriber_callbacks


# ---------------------------------------------------------------------------
# stop()
# ---------------------------------------------------------------------------


async def test_stop_cancels_background_tasks_and_tears_down_controllers(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """``stop()`` cancels the background task, drains tracked tasks, stops controllers.

    Pin every step in the teardown chain. A graceful shutdown
    that left the bg task spinning would prevent the process from
    exiting on SIGINT — exactly the class of bug a smoke test
    catches that a per-method test doesn't.
    """
    db = DeviceBuilder(make_settings(with_core_path=True))
    await db.start()
    bg_task = db._bg_task
    assert bg_task is not None

    # Add a tracked task so we can verify the drain branch fires.
    drained = asyncio.Event()

    async def _tracked() -> None:
        try:
            await drained.wait()
        except asyncio.CancelledError:
            drained.set()
            raise

    db.create_background_task(_tracked())

    await db.stop()

    # Bg task cancelled.
    assert bg_task.done()
    # Tracked task observed cancellation.
    assert drained.is_set()
    # ``DevicesController.stop()`` clears its ``_unsub_job_completed``
    # back to ``None``, which is the externally-observable signal
    # that the controller-stop branch ran. ``EditorController.stop()``
    # has its own teardown path but no equivalent attr to inspect.
    assert db.devices is not None
    assert db.devices._unsub_job_completed is None  # type: ignore[attr-defined]
    # Executor pool drained.
    assert db._executor is None


async def test_on_shutdown_releases_network_before_local_flush(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """on_shutdown frees the network resources; stop() then only flushes local (latch holds)."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    await db.start()
    assert db.devices is not None

    # on_shutdown fires the network teardown early...
    await db._on_shutdown(MagicMock())
    assert db._network_stopped is True
    assert db.devices._unsub_job_completed is None  # type: ignore[attr-defined]
    # ...but the local flush hasn't run yet — the executor pool is still live.
    assert db._executor is not None

    # stop() must not repeat the network teardown; it only flushes local state.
    db.devices.stop = AsyncMock()  # would be awaited again if the latch failed
    await db.stop()
    db.devices.stop.assert_not_awaited()
    assert db._executor is None


async def test_on_shutdown_error_is_swallowed_retried_and_local_flush_runs(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """A network-teardown raise in on_shutdown is retried by stop(); local still flushes."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    await db.start()
    assert db.devices is not None

    real_stop = db.devices.stop
    calls = {"n": 0}

    async def flaky_stop() -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("zeroconf close boom")
        await real_stop()

    db.devices.stop = flaky_stop  # type: ignore[method-assign]

    # on_shutdown runs _stop_network; devices.stop raises; _on_shutdown logs it.
    await db._on_shutdown(MagicMock())  # must not raise
    assert db._network_stopped is False  # not latched, so a retry is possible

    # on_cleanup -> stop() retries the network teardown, then flushes local.
    await db.stop()
    assert calls["n"] == 2  # the failed teardown was retried
    assert db._network_stopped is True
    assert db._executor is None  # local flush ran despite the earlier error


async def test_stop_flushes_local_even_when_network_teardown_keeps_failing(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """A persistently failing network teardown still runs the local flush (stop()'s finally)."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    await db.start()
    assert db.devices is not None
    db.devices.stop = AsyncMock(side_effect=RuntimeError("wedged"))  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="wedged"):
        await db.stop()
    assert db._executor is None  # local flush ran despite the failure


async def test_stop_network_is_idempotent_under_retry(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """A full second _stop_network pass (the swallowed-error retry) is second-call-safe."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    await db.start()
    assert db.remote_build_offloader is not None
    assert db.remote_build_receiver is not None
    try:
        await db._stop_network()
        # Simulate a swallowed on_shutdown error that left the latch unset.
        db._network_stopped = False
        await db._stop_network()  # the full second pass must not raise
        assert db._network_stopped is True
    finally:
        await db._stop_local()


async def test_create_app_registers_on_shutdown_after_ws_closer(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """The lifecycle app wires ``_on_shutdown`` after ``init_ws_app``'s WS closer."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    await db.start()
    try:
        app = db.create_app(with_lifecycle=True)
        handlers = list(app.on_shutdown)
        assert close_active_websockets in handlers
        assert db._on_shutdown in handlers
        # WS handlers must unwind before the network teardown.
        assert handlers.index(close_active_websockets) < handlers.index(db._on_shutdown)
    finally:
        await db.stop()


async def test_stop_is_safe_without_start(make_settings: MakeSettingsFactory) -> None:
    """``stop()`` on a never-started instance doesn't crash.

    Production calls ``stop()`` from the aiohttp ``on_shutdown``
    hook, which fires even when ``start()`` never completed
    (e.g. early exception during catalog load). The ``if … is
    not None`` guards in ``stop()`` are what make that path
    survivable. Pin them.
    """
    db = DeviceBuilder(make_settings(with_core_path=True))

    # Never called start(); controllers are still ``None``.
    await db.stop()

    # Pool still gets drained even on the early-exit path so the
    # process can exit cleanly.
    assert db._executor is None


def test_install_default_executor_requires_loop(make_settings: MakeSettingsFactory) -> None:
    """Installing the executor before ``start()`` set the loop raises."""
    db = DeviceBuilder(make_settings())
    db.loop = None
    with pytest.raises(RuntimeError, match="loop is not set"):
        db._install_default_executor()


async def test_install_default_executor_requires_live_executor(
    make_settings: MakeSettingsFactory,
) -> None:
    """Installing after the executor was shut down raises."""
    db = DeviceBuilder(make_settings())
    db.loop = asyncio.get_running_loop()
    db._executor = None
    with pytest.raises(RuntimeError, match="already shut down"):
        db._install_default_executor()


async def test_ping_command_returns_pong(
    make_settings: MakeSettingsFactory, _hermetic_lifecycle: None
) -> None:
    """The registered ``ping`` handler answers ``pong``."""
    db = DeviceBuilder(make_settings(with_core_path=True))
    await db.start()
    try:
        assert await db.command_handlers["ping"]() == {"pong": True}
    finally:
        await db.stop()

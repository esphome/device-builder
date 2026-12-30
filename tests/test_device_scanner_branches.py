"""Defensive-branch coverage for ``DeviceScanner``.

The ordering / index tests in ``test_device_scanner_order.py``
exercise the happy path and a couple of failure modes
(``load_device_from_storage`` raising). The branches pinned here
are smaller — early returns, OSError handlers, and the ``by_path``
read-only accessor — that don't fit the ordering narrative but
keep regressions in the scanner's failure-mode behaviour from
slipping through. A failing scan would silently degrade dashboard
state (devices missing, mDNS dedupe wrong, restart-time crash on
an unreadable YAML); these tests pin the silent-skip behaviour
so the regression surfaces in CI rather than in a user's logs.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from esphome.core import CORE

from esphome_device_builder.controllers._device_scanner import (
    DeviceFileMetadata,
    DeviceScanner,
    ScanChange,
)
from esphome_device_builder.helpers.device_yaml._parsing import CONTENT_FINGERPRINT_VERSION
from esphome_device_builder.models import Device
from tests.conftest import bump_mtime


def _stub_metadata(_config_dir: Path, _filename: str) -> DeviceFileMetadata:
    return DeviceFileMetadata(board_id="", ip="", expected_config_hash="")


def _stub_metadata_with_list(_config_dir: Path, _filename: str) -> DeviceFileMetadata:
    """Metadata of a device whose dependency list was persisted, so a shallow scan stays shallow."""
    return DeviceFileMetadata(board_id="", ip="", expected_config_hash="", dependencies=())


def _make_scanner(
    config_dir: Path, *, persisted_dependencies: bool = False
) -> tuple[DeviceScanner, list[tuple[ScanChange, Device, Device | None]]]:
    """Build a scanner with a recording on_change callback."""
    events: list[tuple[ScanChange, Device, Device | None]] = []
    resolver = _stub_metadata_with_list if persisted_dependencies else _stub_metadata
    scanner = DeviceScanner(
        config_dir=config_dir,
        make_metadata_resolver=lambda: resolver,
        on_change=lambda kind, device, previous: events.append((kind, device, previous)),
        derive_board_id=lambda *_: "",
    )
    return scanner, events


def _write_yaml(config_dir: Path, name: str) -> Path:
    path = config_dir / f"{name}.yaml"
    path.write_text(f"esphome:\n  name: {name}\n", encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# by_path accessor
# ---------------------------------------------------------------------------


async def test_by_path_returns_live_mapping(tmp_path: Path) -> None:
    """``by_path`` exposes the path → Device dict the scanner maintains.

    Documented as "treat as read-only"; pin that the contents
    reflect the most recent scan and that the keys are the
    absolute YAML paths the scanner walked. Used by callers that
    need to look up a device by configuration filename without
    paying the O(n) cost of iterating ``devices``.
    """
    cfg = tmp_path / "configs"
    cfg.mkdir()
    yaml_path = _write_yaml(cfg, "kitchen")
    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=path.stem, friendly_name=path.stem, configuration=path.name
        ),
    ):
        scanner, _ = _make_scanner(cfg)
        await scanner.scan()

    by_path = scanner.by_path
    assert list(by_path.keys()) == [yaml_path]
    assert by_path[yaml_path].name == "kitchen"


# ---------------------------------------------------------------------------
# reload — failure-mode branches
# ---------------------------------------------------------------------------


async def test_reload_returns_false_when_loader_fails(tmp_path: Path) -> None:
    """``reload`` returns ``False`` when the loader logs+skips the file.

    ``_load_devices`` swallows exceptions from
    ``load_device_from_storage`` and returns an empty dict for
    that path. The reload-specific guard treats that as
    "couldn't refresh" — pin the False return so callers (e.g. the
    firmware controller's post-build refresh) don't proceed as if
    the device's metadata is fresh after a parse failure.
    """
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")

    # Initial scan succeeds so the path is tracked.
    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=path.stem, friendly_name=path.stem, configuration=path.name
        ),
    ):
        scanner, events = _make_scanner(cfg)
        await scanner.scan()
    events.clear()

    # Reload pass: loader raises, ``_load_devices`` swallows + returns {}.
    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=ValueError("simulated parse failure"),
    ):
        ok = await scanner.reload("kitchen.yaml")

    assert ok is False
    # The scanner did not fire an UPDATED event for the failed reload.
    assert events == []
    assert scanner.poisoned_configurations() == ["kitchen.yaml"]

    # The failure poisoned the cache key: the next scan re-reads the
    # unchanged file instead of trusting the stale row forever.
    retried: list[str] = []

    def _retry(path: Path, *_a: Any, **_kw: Any) -> Device:
        retried.append(path.name)
        return Device(name=path.stem, friendly_name=path.stem, configuration=path.name)

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=_retry,
    ):
        await scanner.scan()

    assert retried == ["kitchen.yaml"]
    assert scanner.poisoned_configurations() == []


async def test_reload_swallows_oserror_on_post_load_stat(tmp_path: Path) -> None:
    """A stat failure after a successful load doesn't break the reload.

    ``reload`` re-stats the file after the load to refresh the
    cache key. If the YAML disappears in that race window
    (atomic-save editor, parallel deletion), the stat raises
    OSError — the reload still returns ``True`` because the
    Device was loaded; the cache key just stays stale until the
    next full scan re-evaluates it.
    """
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=path.stem, friendly_name=path.stem, configuration=path.name
        ),
    ):
        scanner, events = _make_scanner(cfg)
        await scanner.scan()
    events.clear()

    # The patched loader bypasses any internal ``stat`` calls inside
    # ``load_device_from_storage``, so the only ``Path.stat`` call
    # the reload makes is the post-load cache-key refresh on the
    # tracked YAML. Fail it unconditionally for that path.
    yaml_path = cfg / "kitchen.yaml"
    real_stat = Path.stat

    def _stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == yaml_path:
            raise OSError("simulated stat failure")
        return real_stat(self, *args, **kwargs)

    with (
        patch.object(Path, "stat", _stat),
        patch(
            "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
            side_effect=lambda path, *_a, **_kw: Device(
                name=path.stem, friendly_name="Kitchen Renamed", configuration=path.name
            ),
        ),
    ):
        ok = await scanner.reload("kitchen.yaml")

    assert ok is True
    # RELOADED still fired with the freshly-loaded Device.
    assert [(kind, dev.friendly_name) for kind, dev, _prev in events] == [
        (ScanChange.RELOADED, "Kitchen Renamed")
    ]


# ---------------------------------------------------------------------------
# _build_cache_keys — stat OSError fallback
# ---------------------------------------------------------------------------


async def test_scan_skips_yamls_that_fail_to_stat(tmp_path: Path) -> None:
    """A YAML that ``util.list_yaml_files`` finds but ``stat`` rejects is skipped.

    Real-world trigger: a broken symlink in the config dir, or a
    file the dashboard's user can list (read on the directory)
    but not stat (no read on the file itself, e.g. mode 0000 or
    a parent path that lost the +x bit between the listdir and
    the stat). Without the OSError handler the scan would crash
    and every other device on disk would vanish from the
    dashboard until the operator removed the offending file.
    """
    cfg = tmp_path / "configs"
    cfg.mkdir()
    good = _write_yaml(cfg, "good")
    broken = _write_yaml(cfg, "broken")

    real_stat = Path.stat

    def _stat(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == broken:
            raise OSError("permission denied")
        return real_stat(self, *args, **kwargs)

    with (
        patch.object(Path, "stat", _stat),
        patch(
            "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
            side_effect=lambda path, *_a, **_kw: Device(
                name=path.stem, friendly_name=path.stem, configuration=path.name
            ),
        ),
    ):
        scanner, _ = _make_scanner(cfg)
        await scanner.scan()

    # Only the good YAML lands in the cache.
    assert [d.name for d in scanner.devices] == ["good"]
    assert good in scanner.by_path
    assert broken not in scanner.by_path


async def test_scan_survives_a_failing_change_handler(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A handler that raises for one path is logged; the other paths still index and notify."""
    events: list[str] = []

    def _on_change(kind: ScanChange, device: Device, _previous: Device | None) -> None:
        if device.name == "bad":
            raise RuntimeError("handler bug")
        events.append(f"{kind.name}:{device.name}")

    scanner = DeviceScanner(
        config_dir=tmp_path,
        make_metadata_resolver=lambda: _stub_metadata,
        on_change=_on_change,
        derive_board_id=lambda *_: "",
    )
    _write_yaml(tmp_path, "bad")
    _write_yaml(tmp_path, "good")

    await scanner.scan()

    assert events == ["ADDED:good"]
    assert sorted(d.name for d in scanner.devices) == ["bad", "good"]
    assert "Scan change handler failed for bad.yaml" in caplog.text


async def test_reload_survives_a_failing_change_handler(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A handler that raises on RELOADED is logged; the reload still reports success."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")
    friendly = "first"

    def _on_change(kind: ScanChange, _device: Device, _previous: Device | None) -> None:
        if kind is ScanChange.RELOADED:
            raise RuntimeError("handler bug")

    scanner = DeviceScanner(
        config_dir=cfg,
        make_metadata_resolver=lambda: _stub_metadata,
        on_change=_on_change,
        derive_board_id=lambda *_: "",
    )
    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=path.stem, friendly_name=friendly, configuration=path.name
        ),
    ):
        await scanner.scan()
        friendly = "second"
        assert await scanner.reload("kitchen.yaml") is True

    assert "Scan change handler failed for kitchen.yaml" in caplog.text


# ---------------------------------------------------------------------------
# on_change previous-device argument
# ---------------------------------------------------------------------------


async def test_scan_updated_passes_previous_device(tmp_path: Path) -> None:
    """UPDATED carries the previously indexed Device; ADDED carries None."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    yaml_path = _write_yaml(cfg, "kitchen")

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=path.stem, friendly_name=path.stem, configuration=path.name
        ),
    ):
        scanner, events = _make_scanner(cfg)
        await scanner.scan()
        assert [(kind, prev) for kind, _dev, prev in events] == [(ScanChange.ADDED, None)]
        first_device = events[0][1]
        events.clear()

        # Bump the cache key so the next scan classifies UPDATED.
        yaml_path.write_text("esphome:\n  name: kitchen\n# edit\n", encoding="utf-8")
        await scanner.scan()

    assert [kind for kind, _dev, _prev in events] == [ScanChange.UPDATED]
    # Identity, not equality — an equal rebuilt Device must not pass.
    assert events[0][2] is first_device


async def test_reload_passes_previous_device(tmp_path: Path) -> None:
    """RELOADED carries the pre-reload Device as previous."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")
    builds = iter(["first", "second"])

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=path.stem, friendly_name=next(builds), configuration=path.name
        ),
    ):
        scanner, events = _make_scanner(cfg)
        await scanner.scan()
        first_device = events[0][1]
        events.clear()
        assert await scanner.reload("kitchen.yaml") is True

    assert [kind for kind, _dev, _prev in events] == [ScanChange.RELOADED]
    # Identity, not equality — an equal rebuilt Device must not pass.
    assert events[0][2] is first_device


async def test_reload_suppresses_event_for_identical_rebuild(tmp_path: Path) -> None:
    """A reload whose rebuilt Device equals the indexed one fires no change event."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=path.stem, friendly_name=path.stem, configuration=path.name
        ),
    ):
        scanner, events = _make_scanner(cfg)
        await scanner.scan()
        events.clear()
        assert await scanner.reload("kitchen.yaml") is True

    assert events == []


async def test_scan_removed_passes_none_previous(tmp_path: Path) -> None:
    """REMOVED carries None: the fired Device already is the prior indexed one."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    yaml_path = _write_yaml(cfg, "kitchen")

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=path.stem, friendly_name=path.stem, configuration=path.name
        ),
    ):
        scanner, events = _make_scanner(cfg)
        await scanner.scan()
        events.clear()
        yaml_path.unlink()
        await scanner.scan()

    assert [(kind, dev.name, prev) for kind, dev, prev in events] == [
        (ScanChange.REMOVED, "kitchen", None)
    ]


# ---------------------------------------------------------------------------
# index-before-callback ordering
# ---------------------------------------------------------------------------


async def test_reload_rebuckets_index_before_firing_callback(tmp_path: Path) -> None:
    """A rename reload re-keys the name index before ``on_change`` observes it."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")
    names = iter(["old-kitchen", "kitchen"])
    observed: list[tuple[list[Device], list[Device]]] = []
    holder: list[DeviceScanner] = []

    def _on_change(kind: ScanChange, _device: Device, _previous: Device | None) -> None:
        if kind is ScanChange.RELOADED:
            observed.append(
                (holder[0].get_by_name("old-kitchen"), holder[0].get_by_name("kitchen"))
            )

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=next(names), friendly_name=path.stem, configuration=path.name
        ),
    ):
        scanner = DeviceScanner(
            config_dir=cfg,
            make_metadata_resolver=lambda: _stub_metadata,
            on_change=_on_change,
            derive_board_id=lambda *_: "",
        )
        holder.append(scanner)
        await scanner.scan()
        assert await scanner.reload("kitchen.yaml") is True

    old_bucket, new_bucket = observed[0]
    assert old_bucket == []
    assert [d.name for d in new_bucket] == ["kitchen"]


async def test_scan_rebuckets_index_before_firing_callback(tmp_path: Path) -> None:
    """An UPDATED rename scan re-keys the name index before ``on_change`` observes it."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    yaml_path = _write_yaml(cfg, "kitchen")
    names = iter(["old-kitchen", "kitchen"])
    observed: list[tuple[list[Device], list[Device]]] = []
    holder: list[DeviceScanner] = []

    def _on_change(kind: ScanChange, _device: Device, _previous: Device | None) -> None:
        if kind is ScanChange.UPDATED:
            observed.append(
                (holder[0].get_by_name("old-kitchen"), holder[0].get_by_name("kitchen"))
            )

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=lambda path, *_a, **_kw: Device(
            name=next(names), friendly_name=path.stem, configuration=path.name
        ),
    ):
        scanner = DeviceScanner(
            config_dir=cfg,
            make_metadata_resolver=lambda: _stub_metadata,
            on_change=_on_change,
            derive_board_id=lambda *_: "",
        )
        holder.append(scanner)
        await scanner.scan()
        yaml_path.write_text("esphome:\n  name: kitchen\n# touched\n", encoding="utf-8")
        await scanner.scan()

    old_bucket, new_bucket = observed[0]
    assert old_bucket == []
    assert [d.name for d in new_bucket] == ["kitchen"]


# ---------------------------------------------------------------------------
# shallow scan threading
# ---------------------------------------------------------------------------


def _shallow_capturing_loader(seen: list[bool]) -> Any:
    """Loader stub recording the ``shallow`` kwarg it was called with."""

    def _capture(path: Path, *_a: Any, **kw: Any) -> Device:
        seen.append(kw.get("shallow", False))
        return Device(name=path.stem, friendly_name=path.stem, configuration=path.name)

    return _capture


@pytest.mark.parametrize("persisted", [True, False])
async def test_scan_shallow_threads_to_loader(tmp_path: Path, persisted: bool) -> None:
    """``scan(shallow=True)`` stays shallow only for a device whose dependency list is persisted."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")
    seen: list[bool] = []

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=_shallow_capturing_loader(seen),
    ):
        scanner, _ = _make_scanner(cfg, persisted_dependencies=persisted)
        await scanner.scan(shallow=True)

    assert seen == [persisted]


async def test_scan_default_is_deep(tmp_path: Path) -> None:
    """A bare ``scan()`` loads deep."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")
    seen: list[bool] = []

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=_shallow_capturing_loader(seen),
    ):
        scanner, _ = _make_scanner(cfg)
        await scanner.scan()

    assert seen == [False]


async def test_reload_after_shallow_scan_is_deep(tmp_path: Path) -> None:
    """``reload`` always loads deep, even for a device seeded by a shallow scan."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")
    seen: list[bool] = []

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=_shallow_capturing_loader(seen),
    ):
        scanner, _ = _make_scanner(cfg, persisted_dependencies=True)
        await scanner.scan(shallow=True)
        assert await scanner.reload("kitchen.yaml") is True

    assert seen == [True, False]


async def test_plain_scan_does_not_redeepen_shallow_rows(tmp_path: Path) -> None:
    """Sticky-shallow: a later plain ``scan()`` skips an unchanged shallow row."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _write_yaml(cfg, "kitchen")
    seen: list[bool] = []

    with patch(
        "esphome_device_builder.controllers._device_scanner.load_device_from_storage",
        side_effect=_shallow_capturing_loader(seen),
    ):
        scanner, _ = _make_scanner(cfg, persisted_dependencies=True)
        await scanner.scan(shallow=True)
        await scanner.scan()

    # The unchanged cache key skipped the file entirely; only reload /
    # request deepens the row.
    assert seen == [True]


# ---------------------------------------------------------------------------
# Dependency files in the change key
# ---------------------------------------------------------------------------


def _write_package_fleet(config_dir: Path) -> tuple[Path, Path]:
    """``kitchen.yaml`` pulling in ``packages/common.yaml``; ``porch.yaml`` standalone."""
    (config_dir / "packages").mkdir()
    package = config_dir / "packages" / "common.yaml"
    package.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    kitchen = config_dir / "kitchen.yaml"
    kitchen.write_text("packages:\n  common: !include packages/common.yaml\n", encoding="utf-8")
    _write_yaml(config_dir, "porch")
    return kitchen, package


async def test_dependency_edit_fires_updated_for_dependents_only(tmp_path: Path) -> None:
    """A package edit surfaces as UPDATED on the devices that pull it in and nowhere else."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    kitchen, package = _write_package_fleet(cfg)
    scanner, events = _make_scanner(cfg)

    await scanner.scan()
    assert sorted((kind, device.name) for kind, device, _ in events) == [
        (ScanChange.ADDED, "kitchen"),
        (ScanChange.ADDED, "porch"),
    ]
    assert scanner.by_path[kitchen].dependencies == ("packages/common.yaml",)
    events.clear()
    await scanner.scan()
    assert events == []

    package.write_text("esphome:\n  name: kitchen\nlogger:\n", encoding="utf-8")
    bump_mtime(package)
    await scanner.scan()

    assert [(kind, device.name) for kind, device, _ in events] == [(ScanChange.UPDATED, "kitchen")]
    _, device, previous = events[0]
    assert previous is not None
    assert device.content_fingerprint != previous.content_fingerprint
    events.clear()
    await scanner.scan()
    assert events == []


async def test_secret_edit_updates_a_device_whose_package_probes_an_absent_secrets_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A package's ``!secret`` probes ``packages/secrets.yaml``; its absence blanks nothing."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    # esphome falls back to the secrets file beside ``CORE.config_path``, the dashboard sentinel.
    monkeypatch.setattr(CORE, "config_path", cfg / "__dashboard__.yaml")
    (cfg / "packages").mkdir()
    (cfg / "packages" / "common.yaml").write_text(
        "esphome:\n  name: kitchen\napi:\n  encryption:\n    key: !secret api_key\n",
        encoding="utf-8",
    )
    secrets = cfg / "secrets.yaml"
    secrets.write_text("api_key: abc\n", encoding="utf-8")
    kitchen = cfg / "kitchen.yaml"
    kitchen.write_text("packages:\n  common: !include packages/common.yaml\n", encoding="utf-8")
    scanner, events = _make_scanner(cfg)

    with caplog.at_level(logging.WARNING):
        await scanner.scan()
        first = scanner.by_path[kitchen].content_fingerprint
        events.clear()
        await scanner.scan()
        assert events == []

        secrets.write_text("api_key: xyz\n", encoding="utf-8")
        bump_mtime(secrets)
        await scanner.scan()

    assert "packages/secrets.yaml" in scanner.by_path[kitchen].dependencies
    assert [(kind, device.name) for kind, device, _ in events] == [(ScanChange.UPDATED, "kitchen")]
    assert first.startswith(CONTENT_FINGERPRINT_VERSION)
    assert events[0][1].content_fingerprint not in ("", first)
    assert not [r for r in caplog.records if "Could not read" in r.getMessage()]


async def test_dependency_touch_fires_one_updated_with_the_digest_unchanged(
    tmp_path: Path,
) -> None:
    """An mtime-only change reloads once; the digest the regen gate reads stays put."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    _, package = _write_package_fleet(cfg)
    scanner, events = _make_scanner(cfg)
    await scanner.scan()
    events.clear()

    bump_mtime(package)
    await scanner.scan()

    assert [(kind, device.name) for kind, device, _ in events] == [(ScanChange.UPDATED, "kitchen")]
    _, device, previous = events[0]
    assert previous is not None
    assert device.content_fingerprint == previous.content_fingerprint
    events.clear()
    await scanner.scan()
    assert events == []


async def test_reload_keeps_dependency_keys_so_the_next_scan_is_quiet(tmp_path: Path) -> None:
    """A reload re-stats the device file and carries the dependency keys the load read against."""
    cfg = tmp_path / "configs"
    cfg.mkdir()
    kitchen, package = _write_package_fleet(cfg)
    scanner, events = _make_scanner(cfg)
    await scanner.scan()
    events.clear()

    assert await scanner.reload("kitchen.yaml") is True
    await scanner.scan()

    assert events == []
    stat = package.stat()
    assert scanner._index.cache_key(kitchen)[4] == ((stat.st_mtime_ns, stat.st_size),)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param({}, {"livingroom.yaml": "kitchen.yaml"}, id="starts"),
        pytest.param({"livingroom.yaml": "kitchen.yaml"}, {}, id="ends"),
    ],
)
async def test_scan_lists_one_device_when_a_rename_moves_on_mid_listing(
    tmp_path: Path, before: dict[str, str], after: dict[str, str]
) -> None:
    """A rename that starts or ends while the dir is being read still hides its new YAML."""
    _write_yaml(tmp_path, "kitchen")
    _write_yaml(tmp_path, "livingroom")
    scanner, _ = _make_scanner(tmp_path)
    staged = dict(before)
    scanner._get_staged_renames = lambda: staged
    build_cache_keys = scanner._build_cache_keys

    def _list_then_move_on(*args: Any) -> Any:
        listing = build_cache_keys(*args)
        staged.clear()
        staged.update(after)
        return listing

    with patch.object(scanner, "_build_cache_keys", _list_then_move_on):
        await scanner.scan()

    assert [d.configuration for d in scanner.devices] == ["kitchen.yaml"]

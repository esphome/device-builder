"""Drift + shape checks for the split board catalog artefacts.

The board catalog ships as three coordinated files under
``definitions/``: the slim ``boards.index.json`` (picker shape), the
per-board bodies under ``board_bodies/<id>.json`` (lazy-loaded
detail), and the aggregated ``featured_components.index.json`` (read
once at startup by the components controller). These tests pin:

* the three artefacts reassemble back to what the YAML manifests
  produce — i.e. ``sync_boards.py`` is the only translator;
* the slim index strips body-only fields so the picker doesn't pay
  to read them;
* each body file round-trips through ``BoardCatalogEntry.from_dict``
  standalone (lazy-load is safe);
* the featured-components index is consistent with the body files
  it aggregates over.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import orjson
import pytest
from esphome.components.esp32.boards import BOARDS as ESP32_BOARDS

from esphome_device_builder.definitions import (
    _generic_image_url,
    build_board_catalog_from_manifests,
    load_board_body_from_disk,
    load_board_catalog,
    load_board_index,
    load_featured_components_index,
    load_platform_capabilities_index,
)
from esphome_device_builder.models.boards import (
    RP2_CANONICAL_PLATFORM,
    BoardCatalogEntry,
    BoardCatalogIndex,
    BoardEsphomeConfig,
    BoardHardware,
    BoardPin,
    BoardTag,
    Connectivity,
    DefaultComponent,
    FeaturedBundle,
    FeaturedComponent,
    Platform,
)
from esphome_device_builder.models.common import FieldPreset, PinFeature
from script import sync_boards  # type: ignore[import-not-found]
from script.sync_boards import (
    _LIBRETINY_FAMILIES,
    _NRF52_PLATFORM,
    _augment_rmii_data_pins,
    _augment_rp2040_onboard_ethernet_pins,
    _backfill_donor_pins,
    _backfill_esp32_engineering_sample,
    _backfill_esp32_variants,
    _backfill_mcu,
    _backfill_rp2040_wifi,
    _consolidate_full_setup_bundles,
    _detach_occupancy_pins,
    _fill_detached_esp32_pins,
    _has_pin_conflict,
    _reattach_occupancy_pins,
    _stamp_featured_locked_pins,
    _stamp_featured_requires,
)

_DEFINITIONS_DIR = Path(__file__).parent.parent / "esphome_device_builder" / "definitions"
_BOARDS_INDEX_JSON = _DEFINITIONS_DIR / "boards.index.json"
_BOARDS_BODIES_DIR = _DEFINITIONS_DIR / "board_bodies"
_FEATURED_INDEX_JSON = _DEFINITIONS_DIR / "featured_components.index.json"

# Body-only fields — must be absent from every slim index entry.
_BODY_ONLY_KEYS = frozenset(
    {
        "hardware",
        "pins",
        "featured_components",
        "featured_bundles",
        "default_components",
        "full_config",
    }
)


@pytest.mark.skipif(
    bool(os.environ.get("CI")) and sys.platform != "linux",
    reason="CI's lint drift gate already regenerates and byte-compares the catalog; "
    "re-deriving it on the slow Windows/macOS runners buys nothing",
)
def test_split_artefacts_match_manifests() -> None:
    """
    The committed artefacts reproduce what the manifests produce.

    Scoped to the manifest-derived backbone. Two platform sets matter:
    ``generated`` platforms add disk-only boards from esphome's tables (allowed
    to appear without a manifest); ``esphome_filled`` is the subset whose
    *manifested* pins come from esphome (LibreTiny and nRF52 ship ``pins: []``
    and get filled), which are version-dependent (CI runs beta/dev) so they're excluded
    from the pin compare. RP2040 manifests keep their hand-curated pins, so those
    stay checked; only its disk-only generated boards are exempt. esp8266 is a
    mix: curated manifests stay checked, empty product manifests get filled.
    """
    from_yaml = build_board_catalog_from_manifests(strict=True)
    occupancy = _detach_occupancy_pins(from_yaml.boards)
    # Variant / wifi / mcu backfills are part of emission (sync_boards.build_catalog),
    # so apply them here too or esp32 boards carrying only a PIO board id (and rp2040
    # / LibreTiny boards lacking the WiFi tag or chip series) mismatch disk.
    _backfill_esp32_variants(from_yaml.boards)
    _backfill_esp32_engineering_sample(from_yaml.boards)
    _backfill_rp2040_wifi(from_yaml.boards)
    _backfill_mcu(from_yaml.boards)
    _augment_rp2040_onboard_ethernet_pins(from_yaml.boards)
    # In emission the platform augments fill esp8266 product boards before the
    # donor pass ever sees them; the replay skips those augments, so capture
    # which boards they would have owned before the donor pass claims them.
    esp8266_empty = {
        b.id for b in from_yaml.boards if b.esphome.platform.value == "esp8266" and not b.pins
    }
    _fill_detached_esp32_pins(from_yaml.boards, occupancy)
    _backfill_donor_pins(from_yaml.boards)
    _reattach_occupancy_pins(from_yaml.boards, occupancy)
    _augment_rmii_data_pins(from_yaml.boards)
    _stamp_featured_locked_pins(from_yaml.boards)
    _stamp_featured_requires(from_yaml.boards)
    _consolidate_full_setup_bundles(from_yaml.boards)
    from_disk = load_board_catalog()
    generated = set(_LIBRETINY_FAMILIES) | {
        RP2_CANONICAL_PLATFORM,
        _NRF52_PLATFORM,
        "esp32",
        "esp8266",
    }
    esphome_filled = set(_LIBRETINY_FAMILIES) | {_NRF52_PLATFORM}
    # The catalog predates esphome's nRF52 chip table until a re-sync maps it.
    nrf52_mcu_unsynced = _NRF52_PLATFORM not in load_platform_capabilities_index().board_mcus
    manifest_ids = {b.id for b in from_yaml.boards}
    disk_by_id = {b.id: b for b in from_disk.boards}

    # Boards on disk but not in the manifests are the esphome-generated entries;
    # nothing else should appear out of thin air.
    extra = [b for b in from_disk.boards if b.id not in manifest_ids]
    assert all(b.esphome.platform.value in generated for b in extra), (
        f"Unexpected boards on disk from no manifest: "
        f"{[b.id for b in extra if b.esphome.platform.value not in generated]}"
    )

    for board in from_yaml.boards:
        expected = board.to_dict()
        actual = disk_by_id[board.id].to_dict()
        platform = board.esphome.platform.value
        # esphome_filled manifests ship no pins; esp8266 product manifests ship
        # empty pins filled at sync. Either way pins are esphome-derived and
        # version-dependent here — curated esp8266 pins stay compared.
        if platform in esphome_filled or board.id in esp8266_empty:
            expected.pop("pins", None)
            actual.pop("pins", None)
        if platform == _NRF52_PLATFORM and nrf52_mcu_unsynced:
            expected["esphome"].pop("mcu", None)
            actual["esphome"].pop("mcu", None)
        # Images are vendor-controlled URLs; a manifest image edit shouldn't fail
        # this consistency check until the catalog regenerates. Reachability is
        # validated separately by validate_definitions.py --check-images.
        expected.pop("images", None)
        actual.pop("images", None)
        assert expected == actual, (
            f"{board.id} is out of sync with its manifest. "
            "Run `python script/sync_boards.py` to regenerate."
        )


def test_no_duplicate_platform_name_boards() -> None:
    """
    No two catalog entries share a ``(platform, display-name)``.

    A curated manifest claiming an ESPHome board key under a different id must not
    leave a same-named generated twin in the picker (the WIZnet/Freenove/Sonoff
    duplicates).
    """
    seen: dict[tuple[str, str], str] = {}
    dups: list[str] = []
    for board in load_board_catalog().boards:
        key = (board.esphome.platform.value, board.name)
        if key in seen:
            dups.append(f"{board.name!r}: {board.id} vs {seen[key]}")
        else:
            seen[key] = board.id
    assert not dups, "Duplicate (platform, name) board entries:\n" + "\n".join(dups)


def test_generic_manufacturer_marks_only_plain_chip_boards() -> None:
    """A generic board with ``manufacturer: Generic`` never imports a package."""
    projects = [
        board.id
        for board in load_board_catalog().boards
        if board.is_generic and board.manufacturer == "Generic" and board.package_import_url
    ]
    assert not projects, f"Generic-manufacturer boards importing a package: {projects}"


def test_wiznet_w6300_resolves_to_curated_ethernet_board() -> None:
    """The W6300-EVB-Pico2 lists once, as the curated board carrying onboard ethernet."""
    hits = [b for b in load_board_catalog().boards if b.name == "WIZnet W6300-EVB-Pico2"]
    assert len(hits) == 1
    board = hits[0]
    assert board.esphome.board == "wiznet_6300_evb_pico2"
    assert any(fc.component_id == "ethernet" for fc in board.featured_components)


def test_ethernet_locked_pins_include_nested_clk() -> None:
    """The ethernet ``clk.pin`` (nested under ``clk``) is stamped into ``locked_pins``."""
    hits = [b for b in load_board_catalog().boards if b.id == "esp32-poe-iso-wrover"]
    assert len(hits) == 1
    eth = next(fc for fc in hits[0].featured_components if fc.component_id == "ethernet")
    assert eth.locked_pins == {"clk.pin": 0, "mdc_pin": 23, "mdio_pin": 18, "power_pin": 12}


def test_boards_index_omits_body_fields() -> None:
    """The slim index strips ``hardware`` / ``pins`` / featured_* fields."""
    raw = _BOARDS_INDEX_JSON.read_text(encoding="utf-8")
    payload = orjson.loads(raw)
    for entry in payload["boards"]:
        leaked = _BODY_ONLY_KEYS & entry.keys()
        assert not leaked, f"{entry['id']} leaks body fields to the slim index: {leaked}"


def test_boards_index_omits_default_fields() -> None:
    """``omit_default`` strips empty ``tags`` / ``images`` / ``False`` flags."""
    raw = _BOARDS_INDEX_JSON.read_text(encoding="utf-8")
    # orjson emits compact output (no spaces after ``:``) so the
    # with-space variants would never appear; the no-space checks
    # are the load-bearing ones.
    assert '"tags":[]' not in raw
    assert '"images":[]' not in raw
    assert '"featured":false' not in raw
    assert '"is_generic":false' not in raw
    # ``id`` is required (no default) so it survives the strip —
    # sanity-check that the file still has board content rather
    # than an accidentally-empty regeneration.
    payload = orjson.loads(raw)
    assert len(payload["boards"]) > 100


def test_boards_index_is_one_entry_per_line() -> None:
    """The committed index keeps each board on its own line (merge-conflict shape)."""
    raw = _BOARDS_INDEX_JSON.read_bytes()
    payload = orjson.loads(raw)
    assert len(raw.splitlines()) == len(payload["boards"]) + 5
    entry_lines = raw.splitlines()[2 : 2 + len(payload["boards"])]
    for line, entry in zip(entry_lines, payload["boards"], strict=True):
        assert orjson.loads(line.rstrip(b",")) == entry


def test_featured_index_is_one_board_per_line() -> None:
    """The committed featured map keeps each board's list on its own line."""
    raw = _FEATURED_INDEX_JSON.read_bytes()
    payload = orjson.loads(raw)
    lines = raw.splitlines()
    assert len(lines) == len(payload) + 2
    for line, key in zip(lines[1:-1], sorted(payload), strict=True):
        assert orjson.loads(b"{" + line.rstrip(b",") + b"}") == {key: payload[key]}


def test_usb_pin_features_match_notes() -> None:
    """A pin noting USB ``D+`` carries ``usb_dp``; ``D-`` carries ``usb_dm``.

    The two are easy to transpose when hand-curating manifests, and the slip
    silently mis-filters the USB pin pickers in the editor.
    """
    offenders: list[str] = []
    for board in load_board_catalog().boards:
        for pin in board.pins:
            notes = pin.notes or ""
            feats = {f.value for f in pin.features}
            if "D+" in notes and "usb_dp" not in feats:
                offenders.append(f"{board.id} GPIO{pin.gpio}: {notes!r} lacks usb_dp")
            if "D-" in notes and "usb_dm" not in feats:
                offenders.append(f"{board.id} GPIO{pin.gpio}: {notes!r} lacks usb_dm")
    assert not offenders, "USB D+/D- pins disagree with their feature flag:\n" + "\n".join(
        offenders
    )


def test_board_body_round_trips_standalone() -> None:
    """A single body file decodes through ``BoardCatalogEntry.from_dict`` directly."""
    # The bodies must be self-describing — the lazy loader reads one
    # file at a time with no slim-entry context, so any required
    # field carried only by the slim index would crash the load.
    index = load_board_index()
    assert index, "boards.index.json is empty — run script/sync_boards.py"
    body = load_board_body_from_disk(index[0].id)
    assert body is not None
    assert body.id == index[0].id


def test_featured_index_matches_per_board_bodies() -> None:
    """Every (board, featured component) in the index matches the body file's list.

    Invariant: ``sync_boards.py`` populates both the per-board
    body's ``featured_components`` and the aggregated
    ``featured_components.index.json`` from the same source, so a
    body and the index for the same board must agree byte-for-byte
    on every entry. A drift here means the registry build sees one
    catalog while the body lazy-load returns another.
    """
    featured_idx = load_featured_components_index()
    assert featured_idx, "featured_components.index.json is empty"

    # Spot-check one board so the test stays fast on the full
    # catalog. The dict iteration order is stable across runs given
    # the sort by ``board_id`` in the sync script.
    board_id, expected = next(iter(featured_idx.items()))
    body = load_board_body_from_disk(board_id)
    assert body is not None
    assert body.featured_components == expected


def test_featured_locked_pins_from_schema() -> None:
    """``locked_pins`` carries the schema-derived GPIO for each locked PIN field."""
    body = load_board_body_from_disk("apollo-esk-1")
    assert body is not None
    by_id = {fc.id: fc for fc in body.featured_components}
    # i2c bus: scl/sda are PIN entries, both locked to bare ints.
    assert by_id["i2c_bus"].locked_pins == {"scl": 0, "sda": 1}
    # A locked pin given as the long-form mapping reduces to its bare GPIO.
    assert by_id["boot_button"].locked_pins == {"pin": 9}
    # A featured component with no locked pins ships an empty (omitted) map.
    assert by_id["aht20"].locked_pins == {}


def test_featured_locked_pins_namespace_io_expander_pins() -> None:
    """An expander channel is a ``provider:hub_id:channel`` token, not a board GPIO."""
    body = load_board_body_from_disk("kincony_b16")
    assert body is not None
    by_id = {fc.id: fc for fc in body.featured_components}
    # pcf8574 expander channel — namespaced so it never aliases board GPIO 0.
    assert by_id["b16_input01"].locked_pins == {"pin": "pcf8574:pcf8574_hub_in_1:0"}
    # A real board GPIO on the same board is still recorded as an int.
    assert by_id["binary_sensor_gpio_17"].locked_pins == {"pin": 48}


def test_full_setup_bundle_synthesized_for_independent_components() -> None:
    """A full-config board of independent featured components gets an ``all_recommended`` bundle."""
    body = load_board_body_from_disk("esp32_relay_x4")
    assert body is not None
    assert body.full_config is True
    by_id = {b.id: b for b in body.featured_bundles}
    assert "all_recommended" in by_id
    assert by_id["all_recommended"].component_ids == [
        "switch_gpio_1",
        "switch_gpio_2",
        "switch_gpio_3",
        "switch_gpio_4",
    ]


def test_full_setup_bundle_skipped_for_curated_optional_board() -> None:
    """A hand-curated board (optional components) gets no synthesized ``all_recommended``."""
    body = load_board_body_from_disk("apollo-esk-1")
    assert body is not None
    assert body.full_config is False
    assert "all_recommended" not in {b.id for b in body.featured_bundles}


def test_full_setup_bundle_skipped_when_existing_bundle_covers_all() -> None:
    """No duplicate ``all_recommended`` when the importer's bundle already covers everything."""
    body = load_board_body_from_disk("arlec_grid_connect_smart_led_globe_cwww")
    assert body is not None
    bundle_ids = {b.id for b in body.featured_bundles}
    assert "all_recommended" not in bundle_ids
    # The one derived bundle already lists every featured component.
    (bundle,) = body.featured_bundles
    assert set(bundle.component_ids) == {fc.id for fc in body.featured_components}


def test_synthesize_full_setup_bundle_gating_and_ordering() -> None:
    """Synthesis is gated on full_config, skips <2 featured, orders existing members first."""

    def _board(
        fids: list[str],
        bundles: tuple[tuple[str, list[str]], ...] = (),
        *,
        full_config: bool = True,
    ) -> BoardCatalogEntry:
        return BoardCatalogEntry(
            id="b",
            name="Board",
            description="d",
            manufacturer="m",
            esphome=BoardEsphomeConfig(platform=Platform.ESP32, board="esp32dev"),
            full_config=full_config,
            featured_components=[FeaturedComponent(id=f, component_id="switch.gpio") for f in fids],
            featured_bundles=[
                FeaturedBundle(id=bid, name=bid, component_ids=members) for bid, members in bundles
            ],
        )

    # Optional-component board (full_config False) is never synthesized into.
    optional = _board(["a", "b"], full_config=False)
    _consolidate_full_setup_bundles([optional])
    assert optional.featured_bundles == []

    # A single featured component needs no bundle.
    single = _board(["only"])
    _consolidate_full_setup_bundles([single])
    assert single.featured_bundles == []

    # A partial dependency bundle is replaced by the single all_recommended:
    # its members come first, standalone after, and the sub-bundle is dropped.
    board = _board(["dep", "consumer", "extra"], bundles=(("c_setup", ["dep", "consumer"]),))
    _consolidate_full_setup_bundles([board])
    (only,) = board.featured_bundles
    assert only.id == "all_recommended"
    assert only.component_ids == ["dep", "consumer", "extra"]
    assert only.name == "Board (full setup)"

    # When a derived bundle already covers every featured component it stays as
    # the single bundle; sibling subset bundles are pruned and no all_recommended
    # is synthesized.
    covered = _board(
        ["dep", "consumer"],
        bundles=(("c_setup", ["dep", "consumer"]), ("d_setup", ["dep"])),
    )
    _consolidate_full_setup_bundles([covered])
    (kept,) = covered.featured_bundles
    assert kept.id == "c_setup"
    assert kept.component_ids == ["dep", "consumer"]


def test_synthesize_full_setup_bundle_skips_pin_conflict() -> None:
    """Two members claiming the same board GPIO get no bundle unless allow_other_uses."""

    def _fc(fid: str, gpio: int, *, allow_other_uses: bool = False) -> FeaturedComponent:
        value: Any = {"number": gpio, "allow_other_uses": True} if allow_other_uses else gpio
        return FeaturedComponent(
            id=fid,
            component_id="switch.gpio",
            fields={"pin": FieldPreset(value=value, locked=True)},
            locked_pins={"pin": gpio},
        )

    def _board(components: list[FeaturedComponent]) -> BoardCatalogEntry:
        return BoardCatalogEntry(
            id="b",
            name="Board",
            description="d",
            manufacturer="m",
            esphome=BoardEsphomeConfig(platform=Platform.ESP32, board="esp32dev"),
            full_config=True,
            featured_components=components,
        )

    # Two plain locked GPIO 13s would fail ESPHome pin validation — no bundle.
    conflict = _board([_fc("a", 13), _fc("b", 13)])
    _consolidate_full_setup_bundles([conflict])
    assert conflict.featured_bundles == []

    # The same pin shared on purpose (allow_other_uses) is fine — bundle stands.
    shared = _board([_fc("a", 13, allow_other_uses=True), _fc("b", 13, allow_other_uses=True)])
    _consolidate_full_setup_bundles([shared])
    assert {b.id for b in shared.featured_bundles} == {"all_recommended"}

    # ESPHome needs *every* usage to allow it; one plain usage still conflicts.
    mixed = _board([_fc("a", 13, allow_other_uses=True), _fc("b", 13)])
    _consolidate_full_setup_bundles([mixed])
    assert mixed.featured_bundles == []

    # The pin-conflict carve-out wins over the covering-bundle collapse: a
    # bundle that lists every (conflicting) component would not compile, so the
    # partial bundles are kept untouched rather than collapsed onto it.
    conflict_covered = _board([_fc("a", 13), _fc("b", 13)])
    conflict_covered.featured_bundles = [
        FeaturedBundle(id="all_setup", name="x", component_ids=["a", "b"]),
        FeaturedBundle(id="a_setup", name="y", component_ids=["a"]),
    ]
    _consolidate_full_setup_bundles([conflict_covered])
    assert [b.id for b in conflict_covered.featured_bundles] == ["all_setup", "a_setup"]


def test_has_pin_conflict_folds_in_list_valued_pins() -> None:
    """A board GPIO claimed by a list-valued pin (octal SPI ``data_pins``) is detected."""
    # ``locked_pins`` holds one canonical pin per key, so an octal ``data_pins``
    # list never lands there; the detector must read the raw fields to see it.
    spi = FeaturedComponent(
        id="bus",
        component_id="spi",
        fields={"data_pins": FieldPreset(value=[6, 7, 15], locked=True)},
        locked_pins={},
    )
    clash = FeaturedComponent(
        id="relay",
        component_id="switch.gpio",
        fields={"pin": FieldPreset(value=7, locked=True)},
        locked_pins={"pin": 7},
    )
    assert _has_pin_conflict([spi, clash]) is True

    no_clash = FeaturedComponent(
        id="relay",
        component_id="switch.gpio",
        fields={"pin": FieldPreset(value=21, locked=True)},
        locked_pins={"pin": 21},
    )
    assert _has_pin_conflict([spi, no_clash]) is False

    # A list item that opts into allow_other_uses isn't a conflict when the
    # colliding usage also allows it (tracked per item, not hardcoded False).
    spi_shared = FeaturedComponent(
        id="bus",
        component_id="spi",
        fields={
            "data_pins": FieldPreset(value=[{"number": 7, "allow_other_uses": True}], locked=True)
        },
        locked_pins={},
    )
    clash_shared = FeaturedComponent(
        id="relay",
        component_id="switch.gpio",
        fields={"pin": FieldPreset(value={"number": 7, "allow_other_uses": True}, locked=True)},
        locked_pins={"pin": 7},
    )
    assert _has_pin_conflict([spi_shared, clash_shared]) is False


def test_omit_default_preserves_meaningful_falsy() -> None:
    """``locked=True`` / falsy non-default ``value`` survive the strip."""
    # ``omit_default`` removes a field only when its runtime value
    # equals the *declared* default. ``FieldPreset.value`` defaults
    # to ``None``, so meaningful ``False`` / ``0`` / ``""`` survive
    # — and ``locked=True`` survives because the declared default
    # is ``False``. The board catalog leans on this asymmetry; pin
    # it so a future "make every preset field optional" sweep
    # doesn't silently break the wire shape.
    assert FieldPreset(value=False).to_dict() == {"value": False}
    assert FieldPreset(value=0).to_dict() == {"value": 0}
    assert FieldPreset(value="").to_dict() == {"value": ""}
    assert FieldPreset(value=5, locked=True).to_dict() == {"value": 5, "locked": True}
    # All-defaults round-trips to an empty dict (the strip's whole point).
    assert FieldPreset().to_dict() == {}


def test_round_trip_all_default_entry_strips_factory_fields() -> None:
    """An all-default ``BoardCatalogEntry`` round-trips losslessly through ``to_dict``."""
    # This is the core safety property: mashumaro's ``omit_default``
    # handling of ``default_factory`` (empty list / dict) has been
    # version-sensitive historically. Pin that the on-wire payload
    # carries *only* the required fields and that ``from_dict``
    # re-defaults every factory-defaulted field on the way back.
    entry = BoardCatalogEntry(
        id="x",
        name="X",
        description="d",
        manufacturer="m",
        esphome=BoardEsphomeConfig(platform=Platform.ESP32, board="esp32dev"),
    )
    payload = entry.to_dict()
    # Every optional / factory-defaulted field is absent on the wire.
    assert payload == {
        "id": "x",
        "name": "X",
        "description": "d",
        "manufacturer": "m",
        "esphome": {"platform": "esp32", "board": "esp32dev"},
    }
    rehydrated = BoardCatalogEntry.from_dict(payload)
    assert rehydrated == entry
    assert rehydrated.hardware == BoardHardware()
    assert rehydrated.images == []
    assert rehydrated.tags == []
    assert rehydrated.pins == []
    assert rehydrated.featured_components == []
    assert rehydrated.featured_bundles == []
    assert rehydrated.default_components == []


def test_round_trip_all_populated_entry_preserves_everything() -> None:
    """An all-populated entry round-trips with every field intact through ``to_dict``."""
    entry = BoardCatalogEntry(
        id="x",
        name="X",
        description="d",
        manufacturer="m",
        esphome=BoardEsphomeConfig(
            platform=Platform.ESP32,
            board="esp32dev",
            variant="esp32s3",
            framework="arduino",
        ),
        hardware=BoardHardware(
            flash_size="4 MB",
            ram_size=320,
            cpu_frequency="240 MHz",
            connectivity=[Connectivity.WIFI, Connectivity.BLUETOOTH],
        ),
        images=["a.png"],
        tags=[BoardTag.DEV_KIT],
        pins=[
            BoardPin(
                gpio=13,
                label="LED",
                features=[PinFeature.ADC],
                available=True,
                occupied_by="Built-in LED",
                notes="n",
            ),
        ],
        docs_url="https://example.com",
        product_url="https://shop.example.com",
        featured=True,
        is_generic=False,
        featured_components=[
            FeaturedComponent(
                id="led",
                component_id="output.gpio",
                name="LED",
                description="onboard",
                fields={"pin": FieldPreset(value=13, locked=True)},
            ),
        ],
        featured_bundles=[
            FeaturedBundle(
                id="status",
                name="Status LED",
                description="combined LED",
                component_ids=["led", "light"],
            ),
        ],
        default_components=[DefaultComponent(id="led", fields={"pin": 13})],
    )
    rehydrated = BoardCatalogEntry.from_dict(entry.to_dict())
    assert rehydrated == entry


def test_slim_index_round_trip_strips_factory_fields() -> None:
    """An all-default ``BoardCatalogIndex`` strips factory-default lists / flags."""
    entry = BoardCatalogIndex(
        id="x",
        name="X",
        description="d",
        manufacturer="m",
        esphome=BoardEsphomeConfig(platform=Platform.ESP32, board="esp32dev"),
    )
    payload = entry.to_dict()
    assert payload == {
        "id": "x",
        "name": "X",
        "description": "d",
        "manufacturer": "m",
        "esphome": {"platform": "esp32", "board": "esp32dev"},
    }
    assert BoardCatalogIndex.from_dict(payload) == entry


def test_wifi_capable_rp2040_boards_carry_the_wifi_tag() -> None:
    """WiFi-capable RP2040 boards (Pico W, etc.) get the WiFi chip; plain ones don't."""
    tags = {b.id: set(b.tags) for b in load_board_index()}
    assert BoardTag.WIFI in tags["rpipicow"]
    assert BoardTag.WIFI in tags["rpipico2w"]
    assert BoardTag.WIFI not in tags.get("rpipico", set())
    assert BoardTag.WIFI not in tags.get("rpipico2", set())
    # The curated generic RP2040 maps to the wifi rpipicow target, so the tag
    # is derived from the pio board, not only from generated boards.
    assert BoardTag.WIFI in tags["generic-rp2040"]
    assert BoardTag.WIFI not in tags.get("generic_rp2350", set())


def test_rp2040_boards_carry_the_chip_mcu_other_platforms_do_not() -> None:
    """RP2040-family entries label their chip series; other platforms leave mcu unset."""
    mcu = {b.id: b.esphome.mcu for b in load_board_index()}
    assert mcu["rpipico2"] == "rp2350"
    assert mcu["rpipico2w"] == "rp2350"
    assert mcu["pimoroni_plasma2350w"] == "rp2350"
    assert mcu["generic_rp2350"] == "rp2350"
    assert mcu["rpipico"] == "rp2040"
    assert mcu["rpipicow"] == "rp2040"
    assert mcu["generic-rp2040"] == "rp2040"
    # ESP32 / ESP8266 boards distinguish chips via ``variant``; mcu stays unset.
    assert mcu["generic-esp32"] is None


def test_libretiny_boards_carry_the_chip_series_mcu() -> None:
    """LibreTiny boards label their chip series so the picker can split the platform."""
    index = list(load_board_index())
    mcu = {b.id: b.esphome.mcu for b in index}
    # BK7231N / BK7231T / BK7231Q fold into one ``bk7231`` filter.
    assert mcu["generic-bk7231n-qfn32-tuya"] == "bk7231"
    assert mcu["generic-bk7231t-qfn32-tuya"] == "bk7231"
    assert mcu["cb3s"] == "bk7231"
    assert mcu["generic-bk7238"] == "bk7238"
    assert mcu["generic-bk7252"] == "bk7251"
    assert mcu["generic-rtl8710bn-2mb-788k"] == "rtl8710b"
    assert mcu["generic-rtl8720cf-2mb-896k"] == "rtl8720c"
    assert mcu["ln-02"] == "ln882h"
    # Every LibreTiny board carries a token; none is stranded from the picker.
    stranded = [
        b.id for b in index if b.esphome.platform.value in _LIBRETINY_FAMILIES and not b.esphome.mcu
    ]
    assert not stranded, stranded


def test_libretiny_mcu_backfill_falls_back_to_the_sole_token() -> None:
    """A board ESPHome doesn't list still gets the platform's sole token."""
    entry = BoardCatalogEntry(
        id="not-an-esphome-board",
        name="Not an ESPHome board",
        description="",
        manufacturer="",
        esphome=BoardEsphomeConfig(platform=Platform.LN882X, board="not-an-esphome-board"),
    )
    _backfill_mcu([entry])
    assert entry.esphome.mcu == "ln882h"


def test_nrf52_mcu_backfill_names_listed_boards_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """An nRF52 board takes its chip; one ESPHome doesn't list stays unset."""
    table = {"nrf52": {"xiao_nrf54lm20a": "nrf54lm20", "xiao_ble": "nrf52840"}}
    monkeypatch.setattr(sync_boards, "board_mcus", lambda: table)
    entries = [
        BoardCatalogEntry(
            id=board,
            name=board,
            description="",
            manufacturer="",
            esphome=BoardEsphomeConfig(platform=Platform.NRF52, board=board),
        )
        for board in ("xiao_nrf54lm20a", "custom")
    ]
    _backfill_mcu(entries)
    assert [entry.esphome.mcu for entry in entries] == ["nrf54lm20", None]


def test_esp32_engineering_sample_matches_esphome_boards_table() -> None:
    """Every esp32 entry's ``engineering_sample`` mirrors ESPHome's ``BOARDS`` flag.

    A pre-rev3 P4 board missing the flag generates rev3-only firmware that
    faults at boot; a rev3 board wrongly carrying it faults the other way.
    """
    index = [b for b in load_board_index() if b.esphome.platform.value == "esp32"]
    assert index
    mismatched = [
        b.id
        for b in index
        if b.esphome.engineering_sample
        != bool(ESP32_BOARDS.get(b.esphome.board, {}).get("engineering_sample"))
    ]
    assert not mismatched, mismatched
    # The known pre-rev3 products are flagged; the rev3 generics are not.
    flagged = {b.id for b in index if b.esphome.engineering_sample}
    assert "waveshare_esp32_p4_wifi6" in flagged
    assert "generic-esp32p4" in flagged
    assert "esp32-p4_r3" not in flagged
    assert "esp32-p4_r3-evboard" not in flagged


def test_logger_hardware_uart_pins_known_console_wirings() -> None:
    """UART-bridge consoles pin UART0; native-JTAG boards keep the default.

    Every Waveshare P4 routes its console Type-C through a CH343P on UART0.
    Native-JTAG boards get the default either implicitly (olimex, no field)
    or restated explicitly when the upstream page pins it (guition).
    """
    uarts = {b.id: b.esphome.logger_hardware_uart for b in load_board_index()}
    for board_id in (
        "waveshare_esp32_p4_wifi6",
        "waveshare_esp32_p4_nano",
        "waveshare_esp32_p4_pico",
        "waveshare_esp32_p4_eth",
        "waveshare_esp32_p4_module_dev_kit",
        "waveshare_esp32_p4_wifi6_dev_kit",
        "waveshare_esp32_p4_wifi6_poe_eth",
    ):
        assert uarts[board_id] == "UART0", board_id
    # Native USB-Serial-JTAG consoles: the upstream page pins the default
    # explicitly (guition) or the board needs nothing (olimex).
    assert uarts["guition_esp32_p4_m3_dev"] == "USB_SERIAL_JTAG"
    assert uarts["esp32-p4-pc"] is None
    # Non-P4 lifts ride the same import path.
    assert uarts["shelly_em_gen3"] == "UART0"
    assert uarts["mirabella_door_window_sensor"] == "UART1"


def test_p4_generated_boards_take_the_revision_matching_generic_pinout() -> None:
    """GPIO54 is a GPIO on pre-rev3 P4 silicon but the VDD_HP_1 rail on rev3.

    Generated boards must inherit the generic pinout of their own revision;
    keying on variant alone let one revision's GPIO54 leak into the other's.
    """
    bodies = {b.id: b for b in load_board_catalog().boards}
    for board_id, usable in (
        ("esp32-p4", True),
        ("esp32-p4_r3", False),
        ("esp32-p4_r3-evboard", False),
        ("generic-esp32p4", True),
        ("generic-esp32p4-r3", False),
    ):
        pin = next(p for p in bodies[board_id].pins if p.gpio == 54)
        assert (pin.available is not False) == usable, board_id


def test_every_board_has_a_docs_url() -> None:
    """No board renders an empty "More info" link; generated boards fall back to platform docs."""
    docs = {b.id: b.docs_url for b in load_board_index()}
    assert all(docs.values()), [bid for bid, url in docs.items() if not url]
    # Generated (unmanifested) boards take the per-platform default.
    assert docs["MyRP_2350B"] == "https://esphome.io/components/rp2.html"
    assert docs["rpipico2w"] == "https://esphome.io/components/rp2.html"


def test_every_platform_has_generic_board_art() -> None:
    """Each platform resolves generic art through the loader's fallback."""
    for platform in Platform:
        assert _generic_image_url(platform.value, None), platform.value


def test_every_manifested_board_carries_art() -> None:
    """Every hand-curated board lands in the catalog with a non-empty ``images``."""
    catalog = build_board_catalog_from_manifests(strict=True)
    assert [b.id for b in catalog.boards if not b.images] == []

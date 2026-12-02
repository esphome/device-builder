"""Tests for the generated ``platform_capabilities.index.json`` and its loader.

The dashboard reads ESP32 / LibreTiny / RP2040 platform metadata off this
committed JSON instead of importing ``esphome.components.esp32`` / ``.wifi``
(which drag espidf / requests / esphome.config onto cold start). These pin that
the committed file parses correctly and stays within the installed esphome's
platform data. The cold-path invariant (those modules absent after import +
start) lives in test_cold_import_floor.py.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from types import SimpleNamespace

import orjson
import pytest
from esphome.components import nrf52 as nrf52_component
from esphome.components.esp32.boards import BOARDS as ESP32_BOARDS
from esphome.components.esp32.const import VARIANTS
from esphome.components.libretiny.const import FAMILY_COMPONENT
from esphome.components.nrf52 import boards as nrf52_boards
from esphome.components.rp2.boards import BOARDS
from esphome.components.wifi import NO_WIFI_VARIANTS

from esphome_device_builder.definitions import (
    EMPTY_PLATFORM_CAPABILITIES,
    _load_platform_capabilities,
    _parse_download_types,
    load_board_index,
    load_platform_capabilities_index,
)
from script import _board_mcus, sync_components  # type: ignore[import-not-found]
from script._board_mcus import board_mcus, nrf52_board_variants  # type: ignore[import-not-found]
from script.sync_components import (  # type: ignore[import-not-found]
    _logger_interface_snapshot,
    _nrf52_board_bootloaders,
)

from .conftest import catalog_releases_ahead as _catalog_releases_ahead


def test_loader_returns_known_platforms() -> None:
    """Smoke that the committed index parses into the expected platform data."""
    caps = load_platform_capabilities_index()
    assert "ESP32" in caps.esp32_variants
    assert "ESP32S3" in caps.esp32_variants
    # Subset, not equality — upstream grows the no-wifi set (2026.7 added
    # ESP32H21 / ESP32H4); pin the stable members plus wifi-capable
    # exclusions so a new variant doesn't churn this smoke test.
    assert {"ESP32H2", "ESP32P4"} <= set(caps.esp32_no_wifi_variants)
    assert "ESP32" not in caps.esp32_no_wifi_variants
    assert "ESP32S3" not in caps.esp32_no_wifi_variants
    assert "bk72xx" in caps.libretiny_families
    # Plain Pico has no native wifi; the Pico W is absent from the no-wifi set.
    assert "rpipico" in caps.rp2040_no_wifi_boards
    assert "rpipicow" not in caps.rp2040_no_wifi_boards


def test_index_within_installed_esphome() -> None:
    """
    Committed index stays within one esphome release of the installed one.

    Tolerate extras on whichever side leads (runtime ahead in the beta/dev
    matrix; catalog ahead when it ships before the docker image's esphome),
    capping a catalog lead at one release. Exact parity is the sync workflow's
    regenerate-and-diff gate.
    """
    caps = load_platform_capabilities_index()
    ahead = _catalog_releases_ahead()
    assert ahead <= 1, (
        f"committed catalog is {ahead} esphome releases ahead of the installed esphome; "
        "the runtime may trail the catalog by at most one release"
    )
    installed_no_wifi_boards = {
        board for board, info in BOARDS.items() if not info.get("wifi", False)
    }
    # firmware_bin_path must be set: since esphome 2026.9 an unset path
    # means "never built" and get_download_types returns no entries.
    sentinel = SimpleNamespace(name="{name}", firmware_bin_path="firmware.bin")
    pairs = [
        (set(caps.esp32_variants), set(VARIANTS)),
        (set(caps.esp32_no_wifi_variants), set(NO_WIFI_VARIANTS)),
        (set(caps.libretiny_families), set(FAMILY_COMPONENT.values())),
        (set(caps.rp2040_no_wifi_boards), installed_no_wifi_boards),
        (set(caps.esp32_board_variants), set(ESP32_BOARDS)),
        # ``.items()``: a board both sides list is the same bootloader on both.
        (set(caps.nrf52_board_bootloaders.items()), set(_nrf52_board_bootloaders().items())),
        (set(caps.nrf52_board_variants.items()), set(nrf52_board_variants().items())),
    ]
    installed_mcus = board_mcus()
    pairs.append((set(caps.board_mcus), set(installed_mcus)))
    for platform in set(caps.board_mcus) & set(installed_mcus):
        indexed_boards, installed_boards = caps.board_mcus[platform], installed_mcus[platform]
        pairs.append((set(indexed_boards), set(installed_boards)))
        # A board both sides list is the same chip on both.
        shared = set(indexed_boards) & set(installed_boards)
        assert {b: indexed_boards[b] for b in shared} == {b: installed_boards[b] for b in shared}
    for component in ("esp32", "esp8266", "rp2"):
        module = importlib.import_module(f"esphome.components.{component}")
        upstream = {entry["file"] for entry in module.get_download_types(sentinel)}
        pairs.append(({entry["file"] for entry in caps.download_types[component]}, upstream))

    # Within one release the newer side is a superset of the older, so assert a
    # subset in the direction set by which side leads: committed index ⊆
    # installed when the runtime leads or matches, installed ⊆ committed index
    # when the catalog leads (it ships before the docker image's esphome).
    for indexed, installed in pairs:
        if ahead >= 1:
            missing = installed - indexed
            assert not missing, f"installed esphome data missing from the newer catalog: {missing}"
        else:
            extra = indexed - installed
            assert not extra, f"committed index data no installed esphome exposes: {extra}"


def test_logger_interface_snapshot_within_installed_esphome() -> None:
    """Checked-in logger snapshot stays within one esphome release of the live schema."""
    live_defaults, live_values = _logger_interface_snapshot()
    caps = load_platform_capabilities_index()
    ahead = _catalog_releases_ahead()
    pairs = [
        (set(caps.logger_interface_defaults.items()), set(live_defaults.items())),
        (set(caps.logger_interface_values), set(live_values)),
    ]
    for indexed, installed in pairs:
        if ahead >= 1:
            missing = installed - indexed
            assert not missing, f"installed logger data missing from the newer catalog: {missing}"
        else:
            extra = indexed - installed
            assert not extra, f"committed logger data no installed esphome exposes: {extra}"


def test_nrf52_board_variants_cover_alias_targets() -> None:
    """A board's full Zephyr name resolves like its short alias."""
    variants = nrf52_board_variants()
    for alias, target in getattr(nrf52_boards, "BOARD_ALIASES", {}).items():
        assert variants[target] == variants[alias]


def test_nrf52_board_variants_follow_zephyr_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """A board building on another Zephyr board takes that board's chip."""
    table = {
        "xiao_nrf54lm20a": {"board": "nrf54lm20dk/nrf54lm20a/cpuapp"},
        "xiao_ble": {},
    }
    monkeypatch.setattr(nrf52_boards, "BOARDS_ZEPHYR", table)
    monkeypatch.setattr(nrf52_boards, "BOARD_ALIASES", {}, raising=False)
    monkeypatch.setattr(
        nrf52_component,
        "_board_variant",
        lambda board: "NRF54LM20" if "nrf54lm20a" in board else "NRF52840",
        raising=False,
    )
    assert nrf52_board_variants() == {"xiao_ble": "NRF52840", "xiao_nrf54lm20a": "NRF54LM20"}


def test_board_mcus_split_nrf52_once_esphome_names_its_chips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The nRF52 boards join the split table, keyed by the chip's catalog token."""
    variants = {"xiao_nrf54lm20a": "NRF54LM20"}
    monkeypatch.setattr(_board_mcus, "nrf52_board_variants", lambda: variants)
    assert board_mcus()["nrf52"] == {"xiao_nrf54lm20a": "nrf54lm20"}
    monkeypatch.setattr(_board_mcus, "nrf52_board_variants", dict)
    assert "nrf52" not in board_mcus()


def test_nrf52_board_variants_fail_without_board_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Losing the board rule while ESPHome names the chips fails the sync."""
    monkeypatch.delattr(nrf52_component, "_board_variant", raising=False)
    monkeypatch.setattr(_board_mcus, "nrf52_variants", lambda: {"NRF54L15"})
    with pytest.raises(RuntimeError, match="_board_variant"):
        nrf52_board_variants()


def test_logger_snapshot_keys_nrf52_variant_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """An nRF52 per-chip default is keyed by the chip, like an esp32 variant."""
    raw = {("hardware_uart",): {"nrf52": "USB_CDC", "nrf52_54l15": "UART0"}}
    monkeypatch.setattr(sync_components, "_collect_platform_defaults", lambda _component: raw)
    monkeypatch.setattr(sync_components, "nrf52_variants", lambda: {"NRF54L15"})
    defaults, _values = _logger_interface_snapshot()
    assert defaults == {"nrf52": "USB_CDC", "nrf54l15": "UART0"}


def test_load_missing_index_is_empty(tmp_path: Path) -> None:
    """A missing index degrades to empty (fail-open), not a raise."""
    assert _load_platform_capabilities(tmp_path / "absent.json") == EMPTY_PLATFORM_CAPABILITIES


def test_load_malformed_index_is_empty(tmp_path: Path) -> None:
    """Unparsable JSON degrades to empty."""
    path = tmp_path / "bad.json"
    path.write_bytes(b"{not valid json")
    assert _load_platform_capabilities(path) == EMPTY_PLATFORM_CAPABILITIES


def test_load_non_mapping_index_is_empty(tmp_path: Path) -> None:
    """A top-level JSON array (not an object) degrades to empty."""
    path = tmp_path / "list.json"
    path.write_bytes(b"[]")
    assert _load_platform_capabilities(path) == EMPTY_PLATFORM_CAPABILITIES


def test_load_coerces_non_list_fields(tmp_path: Path) -> None:
    """A field that isn't a list of strings drops to ``[]``; good fields survive."""
    path = tmp_path / "x.json"
    path.write_bytes(
        orjson.dumps({"esp32_variants": "notalist", "libretiny_families": ["bk72xx", 7]})
    )
    caps = _load_platform_capabilities(path)
    assert caps.esp32_variants == []
    assert caps.libretiny_families == ["bk72xx"]  # the non-str 7 is filtered


def test_load_coerces_string_maps(tmp_path: Path) -> None:
    """The str→str map fields keep valid pairs; anything else drops."""
    path = tmp_path / "x.json"
    path.write_bytes(
        orjson.dumps(
            {
                "esp32_board_variants": {"esp32dev": "ESP32", "bad": 7},
                "logger_interface_defaults": {"esp32c3": "USB_SERIAL_JTAG", "bad": 7},
            }
        )
    )
    caps = _load_platform_capabilities(path)
    assert caps.esp32_board_variants == {"esp32dev": "ESP32"}
    assert caps.logger_interface_defaults == {"esp32c3": "USB_SERIAL_JTAG"}
    path.write_bytes(orjson.dumps({"esp32_board_variants": "notadict"}))
    assert _load_platform_capabilities(path).esp32_board_variants == {}


def test_load_coerces_board_mcus(tmp_path: Path) -> None:
    """The nested board→chip map keeps valid pairs; anything else drops."""
    path = tmp_path / "x.json"
    path.write_bytes(
        orjson.dumps(
            {
                "board_mcus": {
                    "rtl87xx": {"bw15": "rtl8720c", "bad": 7},
                    "rp2": "notadict",
                }
            }
        )
    )
    assert _load_platform_capabilities(path).board_mcus == {"rtl87xx": {"bw15": "rtl8720c"}}
    path.write_bytes(orjson.dumps({"board_mcus": ["notadict"]}))
    assert _load_platform_capabilities(path).board_mcus == {}


def test_board_mcus_name_every_chip_of_the_split_platforms() -> None:
    """The committed snapshot separates the chips the frontend tells apart."""
    mcus = load_platform_capabilities_index().board_mcus
    assert set(mcus["rtl87xx"].values()) == {"rtl8710b", "rtl8720c"}
    assert set(mcus["rp2"].values()) == {"rp2040", "rp2350"}
    assert set(mcus["ln882x"].values()) == {"ln882h"}
    assert "esp32" not in mcus
    # A board that was renamed still resolves by the id an older YAML names.
    assert mcus["ln882x"]["generic-ln882hki"] == "ln882h"


def test_catalog_and_device_name_the_same_chip() -> None:
    """The picker's board and a device compiled for it never disagree on the chip."""
    mcus = load_platform_capabilities_index().board_mcus
    for board in load_board_index():
        chip = mcus.get(board.esphome.platform.value, {}).get(board.esphome.board)
        if chip is not None:
            assert board.esphome.mcu == chip, board.id


def test_parse_download_types_drops_malformed() -> None:
    """Non-list components, non-dict entries, and entries without a str file are dropped."""
    parsed = _parse_download_types(
        {
            "esp32": [
                {"title": "A", "description": "d", "file": "f.bin"},
                {"title": "no file"},
                "not a dict",
            ],
            "esp8266": [{"file": "g.bin"}],
            "bad": "not a list",
        }
    )
    assert parsed["esp32"] == [{"title": "A", "description": "d", "file": "f.bin"}]
    assert parsed["esp8266"] == [{"title": "", "description": "", "file": "g.bin"}]
    assert "bad" not in parsed


def test_parse_download_types_non_dict_is_empty() -> None:
    """A non-dict ``download_types`` block yields an empty map."""
    assert _parse_download_types([]) == {}

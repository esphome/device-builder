"""Unit tests for ``helpers/device_yaml.py``.

Focused on the parsers consumed by the devices controller, where
hand-rolled text scanning makes regression risk meaningful.
"""

from __future__ import annotations

import json
import logging
import os
import time
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
import yaml
from esphome import yaml_util
from esphome.const import ALLOWED_NAME_CHARS
from esphome.core import CORE, EsphomeError

from esphome_device_builder.definitions import (
    load_board_body_from_disk,
    load_board_index,
    load_platform_capabilities_index,
)
from esphome_device_builder.helpers import device_yaml
from esphome_device_builder.helpers.atomic_io import read_text_with_stat
from esphome_device_builder.helpers.device_yaml import (
    LoadBatch,
    _has_native_wifi,
    _parse_inline_value,
    _parsing,
    board_provides_network,
    board_requires_wifi,
    compute_has_pending_changes,
    configuration_stem,
    extract_esphome_meta_from_config,
    generate_adoption_yaml,
    generate_device_yaml,
    generate_minimal_stub_yaml,
    load_device_from_storage,
    parse_esphome_meta,
    parse_platform_from_yaml,
    pending_changes_via_hash,
    resolve_chip_mcu,
    resolve_nrf52_bootloader,
)
from esphome_device_builder.helpers.device_yaml._dependencies import (
    UnreadableDependencyError,
    normalize_dependencies,
    read_dependency_sources,
)
from esphome_device_builder.helpers.device_yaml._loading import (
    _snapshot_source_files,
    load_device_yaml_tracked,
)
from esphome_device_builder.helpers.device_yaml._parsing import (
    CONTENT_FINGERPRINT_VERSION,
    _digest_lines,
    _is_valid_esphome_name,
    config_name_add_mac_suffix,
    device_ap_label,
    extract_component_source_fingerprint,
    extract_config_content_fingerprint,
    extract_logger_baud_rate,
    extract_logger_interface,
    extract_ota_partition_access,
    resolve_esp32_variant,
    resolve_nrf52_variant,
    safe_stat_key,
    yaml_has_name_add_mac_suffix,
)
from esphome_device_builder.helpers.yaml import generate_api_encryption_key
from esphome_device_builder.models import (
    BoardCatalogEntry,
    BoardEsphomeConfig,
    BoardHardware,
    ComponentCatalogEntry,
    ComponentCategory,
    Connectivity,
    DefaultComponent,
    Device,
    DeviceRuntimeState,
    DeviceState,
    Platform,
    ReachabilitySource,
)
from tests._storage_fixtures import write_storage_json
from tests.conftest import bump_mtime


def _make_esp32_board(
    *,
    variant: str | None = None,
    flash_size: str | None = None,
    framework: str | None = None,
    engineering_sample: bool = False,
    logger_hardware_uart: str | None = None,
) -> BoardCatalogEntry:
    """Build a minimal ESP32 ``BoardCatalogEntry`` for the YAML generator.

    Defaults reflect the ESP32 generic dev-kit shape; tests pass
    explicit kwargs to drive each ``if`` branch in
    ``generate_device_yaml``'s ESP32-specific block.
    """
    return BoardCatalogEntry(
        id="esp32-test",
        name="ESP32 Test",
        description="",
        manufacturer="Espressif",
        esphome=BoardEsphomeConfig(
            platform=Platform.ESP32,
            board="esp32dev",
            variant=variant,
            framework=framework,
            engineering_sample=engineering_sample,
            logger_hardware_uart=logger_hardware_uart,
        ),
        hardware=BoardHardware(
            flash_size=flash_size,
            connectivity=[Connectivity.WIFI],
        ),
    )


@pytest.mark.parametrize(
    ("filename", "expected"),
    [
        ("kitchen.yaml", "kitchen"),
        ("kitchen.yml", "kitchen"),
        ("foo.bar.yaml", "foo.bar"),
        ("no-extension", "no-extension"),
        # Stripping is order-tolerant (the helper applies both
        # ``removesuffix`` calls; only one matches per input).
        ("device.yaml.yml", "device.yaml"),
    ],
)
def test_configuration_stem(filename: str, expected: str) -> None:
    """``configuration_stem`` strips ``.yaml`` / ``.yml`` only."""
    assert configuration_stem(filename) == expected


def test_generate_minimal_stub_yaml_has_required_blocks() -> None:
    """Stub YAML carries every block ESPHome's schema requires.

    The wizard's "Empty Configuration" path lands this stub, so a
    fresh device must compile without the user editing anything
    yet. ``esphome.name``, ``esphome.friendly_name``, the
    platform block (``esp32: board: esp32dev``), and a non-empty
    api-encryption key are the load-bearing pieces; the
    "Replace this..." comment carries the silent-bind warning.
    """
    out = generate_minimal_stub_yaml("kitchen", "Kitchen Lamp")
    assert "esphome:\n  name: kitchen\n  friendly_name: Kitchen Lamp\n" in out
    assert "esp32:\n  board: esp32dev\n" in out
    assert "Replace this with your actual platform" in out
    assert 'api:\n  encryption:\n    key: "' in out
    assert "ota:\n  - platform: esphome\n" in out
    assert "  ap:\n    ssid: Kitchen Lamp Fallback Hotspot\n" in out
    assert "\ncaptive_portal:\n" in out


@pytest.mark.parametrize("name", ["8266", "0x1f", "017", "esp-8266"])
def test_generators_emit_name_as_string(name: str) -> None:
    """Every generator's ``name`` parses back as a string, even when number-like."""
    stub = generate_minimal_stub_yaml(name, "Lamp", wifi_secrets_available=False)
    full = generate_device_yaml(
        name, "Lamp", _make_esp32_board(), ssid="", psk="", wifi_secrets_available=False
    )
    adopt = generate_adoption_yaml(
        name,
        "Lamp",
        "k",
        "github://x/y.yaml@main",
        wifi_secrets_available=False,
        api_encryption_key=None,
    )
    for text, section in ((stub, "esphome"), (full, "esphome"), (adopt, "substitutions")):
        parsed = yaml_util.parse_yaml(Path("x.yaml"), text)[section]["name"]
        assert isinstance(parsed, str)
        assert parsed == name


def test_generate_minimal_stub_yaml_emits_per_device_encryption_key() -> None:
    """API encryption key is freshly generated each call.

    Two stubs created with *the same* name + friendly_name still
    differ — the only thing that varies between calls is the
    32-byte ``secrets.token_bytes`` API key. Comparing the
    extracted key lines directly proves the per-device-key
    contract regardless of whether other YAML output ever
    becomes deterministic.
    """
    a = generate_minimal_stub_yaml("kitchen", "Kitchen Lamp")
    b = generate_minimal_stub_yaml("kitchen", "Kitchen Lamp")
    a_key = next(line for line in a.splitlines() if line.lstrip().startswith("key:"))
    b_key = next(line for line in b.splitlines() if line.lstrip().startswith("key:"))
    assert a_key != b_key


def test_parse_meta_plain_values() -> None:
    """No substitutions block: literal values are returned as-is."""
    yaml_content = """
esphome:
  name: my-device
  friendly_name: My Device
  comment: A useful little box
"""
    assert parse_esphome_meta(yaml_content) == (
        "my-device",
        "My Device",
        "A useful little box",
        None,
    )


def test_parse_meta_missing_keys_return_none() -> None:
    """Absent fields return ``None`` so callers can fall back to storage."""
    yaml_content = """
esphome:
  name: my-device
"""
    assert parse_esphome_meta(yaml_content) == ("my-device", None, None, None)


def test_parse_meta_resolves_dollar_substitution() -> None:
    """``$friendly_name`` resolves against the ``substitutions:`` block."""
    yaml_content = """
substitutions:
  friendly_name: "Living Room Lamp"
esphome:
  name: living-room-lamp
  friendly_name: $friendly_name
"""
    _, friendly_name, _, _ = parse_esphome_meta(yaml_content)
    assert friendly_name == "Living Room Lamp"


def test_parse_meta_resolves_brace_substitution() -> None:
    """``${friendly_name}`` brace syntax also resolves."""
    yaml_content = """
substitutions:
  friendly_name: Kitchen
esphome:
  name: kitchen
  friendly_name: ${friendly_name}
"""
    _, friendly_name, _, _ = parse_esphome_meta(yaml_content)
    assert friendly_name == "Kitchen"


def test_parse_meta_resolves_substitution_inside_string() -> None:
    """References that are part of a larger string are interpolated in place."""
    yaml_content = """
substitutions:
  room: Bedroom
esphome:
  friendly_name: "${room} Lamp"
"""
    _, friendly_name, _, _ = parse_esphome_meta(yaml_content)
    assert friendly_name == "Bedroom Lamp"


def test_parse_meta_substitutions_block_after_esphome() -> None:
    """Block order in the file does not matter (single pass + post-resolve)."""
    yaml_content = """
esphome:
  friendly_name: $friendly_name
substitutions:
  friendly_name: "Office"
"""
    _, friendly_name, _, _ = parse_esphome_meta(yaml_content)
    assert friendly_name == "Office"


def test_parse_meta_unknown_reference_left_untouched() -> None:
    """Unknown substitution names stay as the raw ``$token`` in the output."""
    yaml_content = """
substitutions:
  device_name: foo
esphome:
  friendly_name: $missing
"""
    _, friendly_name, _, _ = parse_esphome_meta(yaml_content)
    assert friendly_name == "$missing"


def test_parse_meta_resolves_substitution_in_comment() -> None:
    """Substitutions in ``esphome.comment`` resolve like the other fields."""
    yaml_content = """
substitutions:
  area: Outside
esphome:
  name: well
  comment: "${area} sensor"
"""
    _, _, comment, _ = parse_esphome_meta(yaml_content)
    assert comment == "Outside sensor"


def test_parse_meta_resolves_chained_substitutions() -> None:
    """A substitution whose value references another substitution resolves fully.

    Regression test for substitutions inside ``comment:`` not being
    expanded when the substitution's own value contained a reference
    (e.g. ``comment: "${area}, Well"`` + ``esphome.comment: ${comment}``).
    """
    yaml_content = """
substitutions:
  area: Outside
  comment: "${area}, Well | Irrigation A"
esphome:
  name: well
  comment: ${comment}
"""
    _, _, comment, _ = parse_esphome_meta(yaml_content)
    assert comment == "Outside, Well | Irrigation A"


def test_parse_meta_circular_substitutions_terminate() -> None:
    """Circular substitution references bail out instead of looping forever."""
    yaml_content = """
substitutions:
  a: ${b}
  b: ${a}
esphome:
  name: device
  friendly_name: ${a}
"""
    # Should return without hanging; the exact stuck value is irrelevant
    # — what matters is that the resolver terminates safely.
    _, friendly_name, _, _ = parse_esphome_meta(yaml_content)
    assert friendly_name in {"${a}", "${b}"}


def test_parse_meta_resolves_substitution_from_extras() -> None:
    """Substitutions absent from the file but supplied via *extra_substitutions* resolve.

    Mirrors the regression in #917: the user keeps shared
    substitutions in a ``packages:`` / ``!include`` file, so
    ``friendly_name: $room`` is unresolved when the reader only
    looks at the file-local ``substitutions:`` block.
    """
    yaml_content = """
esphome:
  name: living-room-lamp
  friendly_name: $room
"""
    _, friendly_name, _, _ = parse_esphome_meta(
        yaml_content,
        extra_substitutions={"room": "Living Room"},
    )
    assert friendly_name == "Living Room"


def test_parse_meta_file_substitution_overrides_extras() -> None:
    """File-local ``substitutions:`` win over *extra_substitutions* on key collisions.

    Mirrors esphome's ``do_packages_pass`` precedence: the main
    config's substitutions override package-contributed ones.
    """
    yaml_content = """
substitutions:
  room: "Office"
esphome:
  friendly_name: $room
"""
    _, friendly_name, _, _ = parse_esphome_meta(
        yaml_content,
        extra_substitutions={"room": "Living Room"},
    )
    assert friendly_name == "Office"


def test_parse_meta_extras_fill_gaps_in_file_substitutions() -> None:
    """Keys only present in extras still resolve when the file has its own subs block.

    The two maps are merged, not swapped: a local ``substitutions:``
    block doesn't shadow unrelated keys contributed by a package.
    """
    yaml_content = """
substitutions:
  room: "Office"
esphome:
  friendly_name: "${room} ${suffix}"
"""
    _, friendly_name, _, _ = parse_esphome_meta(
        yaml_content,
        extra_substitutions={"suffix": "Lamp"},
    )
    assert friendly_name == "Office Lamp"


def test_parse_meta_extras_none_matches_default() -> None:
    """Passing ``None`` for *extra_substitutions* matches the no-arg behaviour."""
    yaml_content = """
substitutions:
  room: Bedroom
esphome:
  friendly_name: $room
"""
    assert parse_esphome_meta(yaml_content, extra_substitutions=None) == parse_esphome_meta(
        yaml_content
    )


@pytest.mark.parametrize(
    ("yaml_content", "expected"),
    [
        pytest.param(
            "esphome:\n  name: kitchen\n  friendly_name: Kitchen Lamp\n",
            "Kitchen Lamp",
            id="friendly_wins",
        ),
        pytest.param("esphome:\n  name: kitchen\n", "kitchen", id="name_fallback"),
        pytest.param(
            "substitutions:\n  room: Bedroom\nesphome:\n  name: kitchen\n"
            "  friendly_name: ${room}\n",
            "Bedroom",
            id="substitution_resolves",
        ),
        pytest.param("wifi:\n  ssid: x\n", None, id="no_identity"),
    ],
)
def test_device_ap_label(yaml_content: str, expected: str | None) -> None:
    assert device_ap_label(parse_esphome_meta(yaml_content)) == expected


# ----------------------------------------------------------------------
# compute_has_pending_changes
# ----------------------------------------------------------------------


def test_pending_when_no_binary_yet() -> None:
    """No binary AND no broadcast data → pending (definitionally unflushed)."""
    assert (
        compute_has_pending_changes(
            yaml_mtime=100.0,
            bin_mtime=None,
            expected_config_hash="",
            deployed_config_hash="",
        )
        is True
    )


def test_in_sync_when_hashes_match_even_without_local_binary() -> None:
    """Hash match beats missing ``firmware.bin``.

    ``--only-generate`` writes ``build_info.json`` (so
    ``expected_config_hash`` is set) without producing
    ``firmware.bin``; same for a build directory that's been wiped
    by ``clean`` after a flash. If the device is broadcasting the
    same hash via mDNS, the running firmware was built from this
    YAML — that's authoritative, regardless of whether we still
    have the local artefact.
    """
    assert (
        compute_has_pending_changes(
            yaml_mtime=100.0,
            bin_mtime=None,
            expected_config_hash="abc",
            deployed_config_hash="abc",
        )
        is False
    )


def test_pending_when_yaml_edited_after_compile_and_hashes_unknown() -> None:
    """YAML newer than binary with no hash signal → pending via mtime fallback.

    Pre-#16145 firmware path: the device doesn't broadcast a config
    hash, so we have nothing to compare against and the mtime
    "YAML edited since the last compile" check is the only signal
    we have.
    """
    assert (
        compute_has_pending_changes(
            yaml_mtime=200.0,
            bin_mtime=100.0,
            expected_config_hash="",
            deployed_config_hash="",
        )
        is True
    )


def test_in_sync_when_hashes_match_even_if_yaml_edited() -> None:
    """Matching hashes win over newer YAML mtime.

    Real-world case from the field (Apollo R_PRO-1): the user edits
    the YAML in a way that doesn't change the resolved config —
    whitespace, comment changes, ``--only-generate`` rewriting
    ``StorageJSON`` and bumping the YAML stat — and the
    firmware-canonical hashes still match. The device is genuinely
    in sync; the previous mtime-first ordering reported "Modified"
    in the drawer even with hashes equal, which the user reasonably
    flagged as wrong.
    """
    assert (
        compute_has_pending_changes(
            yaml_mtime=200.0,
            bin_mtime=100.0,
            expected_config_hash="039818dc",
            deployed_config_hash="039818dc",
        )
        is False
    )


def test_pending_when_hashes_diverge_even_if_yaml_unchanged() -> None:
    """Diverging hashes win over an unchanged YAML mtime.

    Mirror image of the case above: ``--only-generate`` updated
    ``expected_config_hash`` after a YAML edit but the device still
    runs the old firmware, so deployed != expected. Hashes are
    authoritative, the mtime side is irrelevant.
    """
    assert (
        compute_has_pending_changes(
            yaml_mtime=100.0,
            bin_mtime=200.0,
            expected_config_hash="aaaa1111",
            deployed_config_hash="bbbb2222",
        )
        is True
    )


def test_in_sync_when_hashes_match_and_yaml_unchanged() -> None:
    """Both hashes known, YAML unchanged since compile → not pending."""
    assert (
        compute_has_pending_changes(
            yaml_mtime=100.0,
            bin_mtime=200.0,
            expected_config_hash="abc",
            deployed_config_hash="abc",
        )
        is False
    )


def test_pending_when_hashes_diverge() -> None:
    """Hashes known and differ → pending (compiled but device runs older firmware)."""
    assert (
        compute_has_pending_changes(
            yaml_mtime=100.0,
            bin_mtime=200.0,
            expected_config_hash="abc",
            deployed_config_hash="def",
        )
        is True
    )


def test_in_sync_when_hashes_unknown_and_yaml_unchanged() -> None:
    """Pre-#16145 firmware path: no hashes, YAML <= binary → not pending."""
    assert (
        compute_has_pending_changes(
            yaml_mtime=100.0,
            bin_mtime=200.0,
            expected_config_hash="",
            deployed_config_hash="",
        )
        is False
    )


def test_in_sync_when_only_one_hash_known() -> None:
    """Half-known hash isn't usable — fall through to the mtime answer."""
    assert (
        compute_has_pending_changes(
            yaml_mtime=100.0,
            bin_mtime=200.0,
            expected_config_hash="abc",
            deployed_config_hash="",
        )
        is False
    )


def test_pending_changes_via_hash_only_when_both_hashes_known_and_differ() -> None:
    """True only on a hash-driven verdict; mtime-driven / unknown reads False."""
    assert pending_changes_via_hash("abc", "def") is True
    assert pending_changes_via_hash("abc", "abc") is False  # in sync
    assert pending_changes_via_hash("abc", "") is False  # device not broadcasting
    assert pending_changes_via_hash("", "def") is False  # never compiled


# ----------------------------------------------------------------------
# parse_esphome_meta — comment branch + edge cases
# ----------------------------------------------------------------------


def test_parse_meta_comment_field() -> None:
    """The ``comment:`` branch of the field-dispatch is exercised.

    Covers the ``else`` arm of the name/friendly_name/comment
    triad — the previous tests only ever hit the first two.
    """
    yaml_content = """
esphome:
  name: my-device
  comment: Hand-built controller
"""
    name, friendly_name, comment, _ = parse_esphome_meta(yaml_content)
    assert name == "my-device"
    assert friendly_name is None
    assert comment == "Hand-built controller"


def test_parse_meta_keeps_hash_inside_unquoted_value() -> None:
    """An unquoted ``#`` inside a meta value is a literal, not a comment trailer."""
    yaml_content = """
esphome:
  name: my-device
  friendly_name: Room#2
  comment: Cost50#tag
"""
    _, friendly_name, comment, _ = parse_esphome_meta(yaml_content)
    assert friendly_name == "Room#2"
    assert comment == "Cost50#tag"


def test_parse_meta_strips_comment_after_quoted_friendly_name() -> None:
    """A comment after a quoted ``friendly_name`` is dropped, quotes too."""
    yaml_content = """
esphome:
  name: test-1
  friendly_name: "Test #1"  # Hello fr_name
"""
    _, friendly_name, _, _ = parse_esphome_meta(yaml_content)
    assert friendly_name == "Test #1"


def test_parse_meta_strips_comment_after_quoted_substitution_value() -> None:
    """A comment after a quoted substitution value doesn't leak into the resolved meta."""
    yaml_content = """
substitutions:
  fname: "Test #2"  # Hello fname
esphome:
  friendly_name: "${fname}"
"""
    _, friendly_name, _, _ = parse_esphome_meta(yaml_content)
    assert friendly_name == "Test #2"


def test_parse_meta_unwinds_single_quote_escape_in_friendly_name() -> None:
    """A single-quoted ``''`` escape collapses to one ``'`` in the parsed value."""
    yaml_content = """
esphome:
  name: test-1
  friendly_name: 'Bob''s Room'
"""
    _, friendly_name, _, _ = parse_esphome_meta(yaml_content)
    assert friendly_name == "Bob's Room"


def test_parse_meta_skips_blank_and_comment_lines_inside_block() -> None:
    """Comment lines and blank lines inside the ``esphome:`` block are skipped.

    Pin the ``stripped.startswith("#") or not stripped`` guard —
    a refactor that dropped it would mis-parse a ``# friendly_name: foo``
    comment as the actual field.
    """
    yaml_content = """
esphome:
  name: my-device

  # friendly_name: this is just a comment, ignore me
  comment: real comment
"""
    name, friendly_name, comment, _ = parse_esphome_meta(yaml_content)
    assert name == "my-device"
    assert friendly_name is None  # comment line wasn't picked up
    assert comment == "real comment"


# ----------------------------------------------------------------------
# parse_esphome_meta — area field
# ----------------------------------------------------------------------


def test_parse_meta_area_field() -> None:
    """``esphome.area`` is captured alongside the other meta fields."""
    yaml_content = """
esphome:
  name: kitchen-lamp
  friendly_name: Kitchen Lamp
  area: Kitchen
"""
    name, friendly_name, _, area = parse_esphome_meta(yaml_content)
    assert name == "kitchen-lamp"
    assert friendly_name == "Kitchen Lamp"
    assert area == "Kitchen"


def test_parse_meta_area_absent_returns_none() -> None:
    """Without an ``area:`` line, ``area`` is ``None`` (not empty string)."""
    yaml_content = """
esphome:
  name: my-device
"""
    *_, area = parse_esphome_meta(yaml_content)
    assert area is None


def test_parse_meta_area_resolves_substitution() -> None:
    """Substitutions referenced from ``area:`` resolve like the other fields."""
    yaml_content = """
substitutions:
  room: "Living Room"
esphome:
  name: lamp
  area: ${room}
"""
    *_, area = parse_esphome_meta(yaml_content)
    assert area == "Living Room"


@pytest.mark.parametrize(
    ("yaml_content", "expected_area"),
    [
        pytest.param(
            """
esphome:
  name: lamp
  area:
    id: kitchen
    name: "Kitchen"
""",
            "Kitchen",
            id="block_form",
        ),
        pytest.param(
            """
esphome:
  name: lamp
  area:
    name: "Kitchen"
    id: kitchen
""",
            "Kitchen",
            id="block_form_name_first",
        ),
        pytest.param(
            """
esphome:
  name: lamp
  area:
    id: bedroom_master
    name: "Bedroom, Master"
""",
            "Bedroom, Master",
            id="block_form_quoted_name_with_comma",
        ),
        pytest.param(
            """
substitutions:
  device_area: "Living Room"
esphome:
  name: lamp
  area:
    id: ${device_area}
    name: "${device_area}"
""",
            "Living Room",
            id="block_form_with_substitution",
        ),
        pytest.param(
            """
esphome:
  name: lamp
  area: {id: kitchen, name: "Kitchen"}
""",
            "Kitchen",
            id="flow_form",
        ),
        pytest.param(
            """
esphome:
  name: lamp
  area: {name: "Kitchen", id: kitchen}
""",
            "Kitchen",
            id="flow_form_name_first",
        ),
        pytest.param(
            """
esphome:
  name: lamp
  area:
    id: kitchen
""",
            None,
            id="block_form_no_name",
        ),
        pytest.param(
            """
esphome:
  name: lamp
  area: {id: kitchen}
""",
            None,
            id="flow_form_no_name",
        ),
        pytest.param(
            """
esphome:
  name: lamp
  area: {id: kitchen, name: "Bedroom, Master"}
""",
            "Bedroom, Master",
            id="flow_form_quoted_name_with_comma",
        ),
        pytest.param(
            """
esphome:
  name: lamp
  area: ""
""",
            "",
            id="explicit_empty_string",
        ),
    ],
)
def test_parse_meta_area_object_shapes(yaml_content: str, expected_area: str | None) -> None:
    """``esphome.area`` resolves across every shape the schema accepts."""
    *_, area = parse_esphome_meta(yaml_content)
    assert area == expected_area


def test_parse_meta_area_block_form_isolates_nested_keys() -> None:
    """Nested ``name:`` / ``id:`` under ``area:`` don't leak to siblings."""
    yaml_content = """
esphome:
  name: lamp
  area:
    id: kitchen
    name: "Kitchen"
  comment: "real comment"
"""
    name, _, comment, area = parse_esphome_meta(yaml_content)
    assert name == "lamp"
    assert area == "Kitchen"
    assert comment == "real comment"


def test_extract_meta_from_config_string_area() -> None:
    """String-form ``area`` resolves against the supplied substitutions."""
    config = {"esphome": {"name": "lamp", "area": "${room}"}}
    name, _, _, area = extract_esphome_meta_from_config(config, {"room": "Kitchen"})
    assert name == "lamp"
    assert area == "Kitchen"


def test_extract_meta_from_config_dict_area_uses_name() -> None:
    """The ``{id, name}`` mapping form surfaces its ``name``, resolved."""
    config = {"esphome": {"area": {"id": "${aid}", "name": "${room}"}}}
    *_, area = extract_esphome_meta_from_config(config, {"aid": "k", "room": "Kitchen"})
    assert area == "Kitchen"


@pytest.mark.parametrize("config", [None, {}, {"esphome": "not-a-dict"}, "nope"])
def test_extract_meta_from_config_no_esphome_block(config: Any) -> None:
    """Missing / malformed config or ``esphome:`` block yields all-``None``."""
    assert extract_esphome_meta_from_config(config) == (None, None, None, None)


def test_extract_config_content_fingerprint_tracks_any_content_edit() -> None:
    """Every non-cosmetic edit moves the digest, address-relevant or not."""
    base = "esphome:\n  name: dev\nwifi:\n  ssid: s\n  use_address: 10.0.0.9\napi:\n"
    fingerprint = extract_config_content_fingerprint(base, ())
    assert fingerprint.startswith(CONTENT_FINGERPRINT_VERSION)
    assert fingerprint != extract_config_content_fingerprint(
        base.replace("  use_address: 10.0.0.9\n", ""), ()
    )
    assert fingerprint != extract_config_content_fingerprint(
        base.replace("api:\n", "api:\n  encryption:\n    key: k\n"), ()
    )


def test_extract_config_content_fingerprint_ignores_comments_blanks_and_trailing_ws() -> None:
    """Blank lines, full-line comments, and trailing whitespace don't move the digest."""
    plain = "wifi:\n  ssid: s\nota:\n"
    cosmetic = "# header\nwifi:\n# a comment\n\n  ssid: s  \nota:\n"
    assert extract_config_content_fingerprint(plain, ()) == extract_config_content_fingerprint(
        cosmetic, ()
    )


def test_extract_config_content_fingerprint_without_content() -> None:
    """Empty or comments-only YAML digests to one versioned value, never the empty string."""
    empty = extract_config_content_fingerprint("", ())
    assert empty.startswith(CONTENT_FINGERPRINT_VERSION)
    assert extract_config_content_fingerprint("# only a comment\n\n", ()) == empty


def test_extract_config_content_fingerprint_covers_dependency_paths_and_lines() -> None:
    """A dependency's path and its lines both move the digest."""
    base = extract_config_content_fingerprint("wifi:\n", ())
    with_a = extract_config_content_fingerprint("wifi:\n", [("a.yaml", "d1")])
    assert with_a != base
    assert with_a != extract_config_content_fingerprint("wifi:\n", [("b.yaml", "d1")])
    assert with_a != extract_config_content_fingerprint("wifi:\n", [("a.yaml", "d2")])


_EXTERNAL_COMPONENTS_YAML = (
    "esphome:\n  name: dev\n"
    "external_components:\n"
    "  - source: github://p1ngb4ck/esphome@storage-testing\n"
    "    components: [esp32]\n"
    "esp32:\n  board: esp32dev\nlogger:\n"
)


def test_extract_component_source_fingerprint_tracks_source_edits_only() -> None:
    """The digest moves with the source blocks, not with the rest of the file."""
    base = _EXTERNAL_COMPONENTS_YAML
    fingerprint = extract_component_source_fingerprint(base)
    assert fingerprint
    assert fingerprint != extract_component_source_fingerprint(
        base.replace("components: [esp32]", "components: [esp32, ota]")
    )
    assert fingerprint != extract_component_source_fingerprint(
        base.replace("@storage-testing", "@main")
    )
    assert fingerprint == extract_component_source_fingerprint(
        base.replace("logger:\n", "logger:\n  level: DEBUG\n")
    )
    assert fingerprint == extract_component_source_fingerprint(
        base.replace("  board: esp32dev\n", "  board: esp32-s3-devkitc-1\n")
    )


def test_extract_component_source_fingerprint_without_source_blocks() -> None:
    """No source block yields the empty fingerprint."""
    assert extract_component_source_fingerprint("esphome:\n  name: dev\nlogger:\n") == ""


def test_extract_component_source_fingerprint_covers_root_merge_key() -> None:
    """A top-level merge key counts as a source block; its edits move the digest."""
    yaml_content = "esphome:\n  name: dev\n<<: !include base.yaml\nlogger:\n"
    fingerprint = extract_component_source_fingerprint(yaml_content)
    assert fingerprint
    assert fingerprint != extract_component_source_fingerprint(
        yaml_content.replace("base.yaml", "base2.yaml")
    )


def test_extract_component_source_fingerprint_captures_zero_indent_sequence() -> None:
    """A zero-indent list under a source block is part of the block; its edits move the digest."""
    yaml_content = (
        "external_components:\n"
        "- source: github://a/b@main\n"
        "  components: [esp32]\n"
        "esp32:\n  board: esp32dev\n"
    )
    fingerprint = extract_component_source_fingerprint(yaml_content)
    assert fingerprint != extract_component_source_fingerprint(
        yaml_content.replace("@main", "@dev")
    )
    assert fingerprint != extract_component_source_fingerprint(
        yaml_content.replace("[esp32]", "[esp32, ota]")
    )


def test_extract_component_source_fingerprint_covers_packages() -> None:
    """A packages edit moves the digest; a package can carry external_components."""
    yaml_content = "esphome:\n  name: dev\npackages:\n  base: !include common/base.yaml\nlogger:\n"
    assert extract_component_source_fingerprint(
        yaml_content
    ) != extract_component_source_fingerprint(
        yaml_content.replace("common/base.yaml", "common/base2.yaml")
    )


def test_extract_component_source_fingerprint_substitutions_only_when_referenced() -> None:
    """A substitutions edit moves the digest only when a source block uses one."""
    referenced = (
        "substitutions:\n  branch: main\nexternal_components:\n  - source: github://a/b@${branch}\n"
    )
    assert extract_component_source_fingerprint(referenced) != extract_component_source_fingerprint(
        referenced.replace("branch: main", "branch: dev")
    )
    literal = (
        "substitutions:\n  branch: main\nexternal_components:\n  - source: github://a/b@main\n"
    )
    assert extract_component_source_fingerprint(literal) == extract_component_source_fingerprint(
        literal.replace("branch: main", "branch: dev")
    )


def test_extract_component_source_fingerprint_ignores_comments_and_blanks() -> None:
    """Full-line comments and blank lines inside a source block must not move the digest."""
    plain = "external_components:\n  - source: github://a/b\nlogger:\n"
    cosmetic = "external_components:\n# a comment\n\n  - source: github://a/b\nlogger:\n"
    assert extract_component_source_fingerprint(plain) == extract_component_source_fingerprint(
        cosmetic
    )


def test_extract_logger_baud_rate_int() -> None:
    """A plain integer baud is returned as-is."""
    assert extract_logger_baud_rate({"logger": {"baud_rate": 19200}}) == 19200


def test_extract_logger_baud_rate_string_coerced() -> None:
    """A quoted-string baud coerces to int."""
    assert extract_logger_baud_rate({"logger": {"baud_rate": "19200"}}) == 19200


def test_extract_logger_baud_rate_resolves_substitution() -> None:
    """A ``${var}`` baud resolves against the supplied substitutions."""
    config = {"logger": {"baud_rate": "${log_baud}"}}
    assert extract_logger_baud_rate(config, {"log_baud": "9600"}) == 9600


def test_extract_logger_baud_rate_zero_disabled() -> None:
    """``baud_rate: 0`` passes through (UART logging disabled)."""
    assert extract_logger_baud_rate({"logger": {"baud_rate": 0}}) == 0


@pytest.mark.parametrize(
    "config",
    [
        None,
        {},
        {"logger": "not-a-dict"},
        {"logger": {}},  # no baud_rate key
        {"logger": {"baud_rate": "${unset}"}},  # unresolved token
        {"logger": {"baud_rate": "fast"}},  # non-numeric
        {"logger": {"baud_rate": True}},  # bool is not a baud
        {"logger": {"baud_rate": -1}},  # negative is invalid
        {"logger": {"baud_rate": "-9600"}},  # negative via string
        {"logger": {"baud_rate": [115200]}},  # non-scalar
    ],
)
def test_extract_logger_baud_rate_none(config: Any) -> None:
    """Missing / malformed / unresolvable / negative baud yields ``None``."""
    assert extract_logger_baud_rate(config) is None


@pytest.mark.parametrize(
    ("config", "platform", "expected"),
    [
        ({"logger": {"hardware_uart": "UART2"}}, "esp8266", "UART2"),
        ({"logger": {"hardware_uart": "usb_serial_jtag"}}, "esp32", "USB_SERIAL_JTAG"),
        ({"logger": None}, "esp8266", "UART0"),  # bare block, platform default
        ({"logger": {}}, "rp2040", "USB_CDC"),
        ({"logger": {}}, "nrf52", "USB_CDC"),
        ({"logger": {}, "esp32": {"variant": "esp32c3"}}, "esp32", "USB_SERIAL_JTAG"),
        ({"logger": {}, "esp32": {"variant": "ESP32-S2"}}, "esp32", "USB_CDC"),
        ({"logger": {}, "esp32": {"variant": "ESP32"}}, "esp32", "UART0"),
    ],
)
def test_extract_logger_interface_resolves(config: dict, platform: str, expected: str) -> None:
    """Explicit ``hardware_uart`` wins; else the platform / variant default."""
    assert extract_logger_interface(config, platform) == expected


def test_extract_logger_interface_resolves_substitution() -> None:
    assert (
        extract_logger_interface({"logger": {"hardware_uart": "$uart"}}, "esp32", {"uart": "uart1"})
        == "UART1"
    )


def test_extract_logger_interface_storage_variant_fills_missing_yaml_variant() -> None:
    config = {"logger": {}, "esp32": {"board": "unknown-board"}}
    assert extract_logger_interface(config, "esp32", None, "ESP32C3") == "USB_SERIAL_JTAG"


def test_resolve_esp32_variant_family_storage_defers_to_board_snapshot() -> None:
    """A never-compiled sidecar seeds the bare family; the board must answer."""
    config = {"esp32": {"board": "esp32-s3-devkitc-1"}}
    assert resolve_esp32_variant(config, None, "esp32") == "esp32s3"
    # Bare family with an unknown board stays unknowable, never UART0's key.
    assert resolve_esp32_variant({"esp32": {"board": "custom"}}, None, "esp32") is None


def test_resolve_esp32_variant_resolves_substitutions() -> None:
    subs = {"chip": "esp32c6", "the_board": "esp32-s3-devkitc-1"}
    assert resolve_esp32_variant({"esp32": {"variant": "$chip"}}, subs) == "esp32c6"
    assert resolve_esp32_variant({"esp32": {"board": "${the_board}"}}, subs) == "esp32s3"


def test_resolve_esp32_variant_unresolved_yaml_variant_falls_back_to_storage() -> None:
    config = {"esp32": {"variant": "${chip}"}}
    assert resolve_esp32_variant(config, None, "ESP32C3") == "esp32c3"


def test_extract_logger_interface_board_snapshot_fallback() -> None:
    config = {"logger": {}, "esp32": {"board": "esp32-s3-devkitc-1"}}
    assert extract_logger_interface(config, "esp32") == "USB_SERIAL_JTAG"


@pytest.fixture
def nrf54l15_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch in an nRF54L15 board and its own logger default."""
    caps = load_platform_capabilities_index()
    patched = caps._replace(
        nrf52_board_variants={"nrf54l15dk": "NRF54L15", "xiao_ble": "NRF52840"},
        logger_interface_defaults={**caps.logger_interface_defaults, "nrf54l15": "UART0"},
    )
    monkeypatch.setattr(_parsing, "load_platform_capabilities_index", lambda: patched)


@pytest.mark.usefixtures("nrf54l15_caps")
def test_extract_logger_interface_nrf52_variant_from_board() -> None:
    """An nRF52 chip with its own default wins; the rest take the platform default."""
    for board, expected in (
        ("nrf54l15dk", "UART0"),
        ("xiao_ble", "USB_CDC"),
        ("custom", "USB_CDC"),
    ):
        config = {"logger": {}, "nrf52": {"board": board}}
        assert extract_logger_interface(config, "nrf52") == expected


@pytest.mark.usefixtures("nrf54l15_caps")
def test_resolve_nrf52_variant() -> None:
    assert resolve_nrf52_variant({"nrf52": {"board": "${b}"}}, {"b": "nrf54l15dk"}) == "nrf54l15"
    assert resolve_nrf52_variant({"nrf52": {"board": "custom"}}) is None
    assert resolve_nrf52_variant({}) is None


@pytest.mark.parametrize(
    ("config", "platform"),
    [
        (None, "esp32"),
        ({}, "esp32"),  # no logger block at all
        ({"logger": {"hardware_uart": "DEFAULT"}}, "bk72xx"),  # runtime-resolved
        ({"logger": {"hardware_uart": "${unset}"}}, "esp32"),  # unresolved token
        ({"logger": {"hardware_uart": True}}, "esp32"),  # non-string
        ({"logger": {}}, "bk72xx"),  # libretiny default is unknowable
        ({"logger": {}}, ""),  # unknown platform
        ({"logger": {}}, "esp32"),  # esp32 with no variant or board
        ({"logger": {}, "esp32": {"board": "no-such-board"}}, "esp32"),
    ],
)
def test_extract_logger_interface_none(config: Any, platform: str) -> None:
    """Unknowable interfaces (no logger, libretiny, unknown variant) yield ``None``."""
    assert extract_logger_interface(config, platform) is None


@pytest.mark.parametrize(
    ("config", "platform", "expected"),
    [
        # The board names the chip, through ESPHome's own tables.
        ({"rtl87xx": {"board": "bw15"}}, "rtl87xx", "rtl8720c"),
        ({"rtl87xx": {"board": "wr2"}}, "rtl87xx", "rtl8710b"),
        ({"rp2": {"board": "rpipicow"}}, "rp2", "rp2040"),
        ({"rp2": {"board": "rpipico2w"}}, "rp2", "rp2350"),
        ({"bk72xx": {"board": "cb3s"}}, "bk72xx", "bk7231"),
        # The pre-rename platform key and alias still resolve.
        ({"rp2040": {"board": "rpipico2w"}}, "rp2040", "rp2350"),
        # A board ESPHome does not list carries its chip itself.
        ({"rtl87xx": {"board": "custom", "family": "RTL8720C"}}, "rtl87xx", "rtl8720c"),
        ({"bk72xx": {"board": "custom", "family": "bk7231n"}}, "bk72xx", "bk7231"),
        ({"rp2": {"variant": "RP2350"}}, "rp2", "rp2350"),
        # The board wins over a family that ESPHome would reject anyway.
        ({"rtl87xx": {"board": "bw15", "family": "RTL8710B"}}, "rtl87xx", "rtl8720c"),
        # A platform with one chip needs no board.
        ({"ln882x": {"board": "custom"}}, "ln882x", "ln882h"),
    ],
)
def test_resolve_chip_mcu_resolves(config: dict, platform: str, expected: str) -> None:
    assert resolve_chip_mcu(config, "", platform) == expected


@pytest.mark.parametrize(
    ("config", "platform"),
    [
        # Platforms that need no split.
        ({"esp32": {"board": "esp32dev"}}, "esp32"),
        ({"esp8266": {"board": "d1_mini"}}, "esp8266"),
        # The chip is not named: never guess one of several.
        ({"rtl87xx": {"board": "custom"}}, "rtl87xx"),
        ({"rtl87xx": {}}, "rtl87xx"),
        ({"rp2": {"board": "custom"}}, "rp2"),
        ({"rp2": {"variant": "RP9999"}}, "rp2"),
        ({"rtl87xx": {"board": "${unset}"}}, "rtl87xx"),
        ({"rtl87xx": {"board": 7}}, "rtl87xx"),
        # A family or variant that is not one of the platform's chips.
        ({"rtl87xx": {"board": "custom", "family": "BK7231N"}}, "rtl87xx"),
        ({"rtl87xx": {"board": "custom", "family": "garbage"}}, "rtl87xx"),
        ({"rp2": {"board": "custom", "family": "rp2350"}}, "rp2"),
        (None, ""),
    ],
)
def test_resolve_chip_mcu_none(config: Any, platform: str) -> None:
    assert resolve_chip_mcu(config, "", platform) is None


def test_resolve_chip_mcu_resolves_nrf52_boards(monkeypatch: pytest.MonkeyPatch) -> None:
    """An nRF52 board names its chip once the snapshot carries nrf52 rows."""
    caps = load_platform_capabilities_index()
    rows = {"xiao_ble": "nrf52840", "xiao_nrf54lm20a": "nrf54lm20", "nrf54l15dk": "nrf54l15"}
    monkeypatch.setattr(
        device_yaml._chip,
        "load_platform_capabilities_index",
        lambda: caps._replace(board_mcus={**caps.board_mcus, "nrf52": rows}),
    )
    assert resolve_chip_mcu({"nrf52": {"board": "xiao_nrf54lm20a"}}, "", "nrf52") == "nrf54lm20"
    assert resolve_chip_mcu(None, "nrf52:\n  board: nrf54l15dk\n", "nrf52") == "nrf54l15"
    assert resolve_chip_mcu({"nrf52": {"board": "custom"}}, "", "nrf52") is None


def test_resolve_chip_mcu_resolves_substitutions() -> None:
    subs = {"the_board": "bw15", "chip": "RP2350"}
    assert resolve_chip_mcu({"rtl87xx": {"board": "${the_board}"}}, "", "rtl87xx", subs) == (
        "rtl8720c"
    )
    assert resolve_chip_mcu({"rp2": {"variant": "$chip"}}, "", "rp2", subs) == "rp2350"


def test_resolve_chip_mcu_reads_the_raw_text_without_a_resolved_config() -> None:
    """A shallow scan has no resolved config; the raw text carries the same fields."""
    assert resolve_chip_mcu(None, "rtl87xx:\n  board: bw15\n", "rtl87xx") == "rtl8720c"
    assert resolve_chip_mcu(None, "rp2040:\n  variant: RP2350\n", "rp2") == "rp2350"
    raw = "rtl87xx:\n  board: custom\n  family: RTL8720C\n"
    assert resolve_chip_mcu(None, raw, "rtl87xx") == "rtl8720c"
    # A trailing comment is not part of the value, as a full load reads it.
    raw = "rtl87xx:\n  board: bw15  # kitchen plug\n"
    assert resolve_chip_mcu(None, raw, "rtl87xx") == "rtl8720c"
    raw = "rtl87xx:\n  board: custom\n  family: 'RTL8720C' # custom module\n"
    assert resolve_chip_mcu(None, raw, "rtl87xx") == "rtl8720c"
    # The same answer as a full load gives for a substituted board.
    raw = "rtl87xx:\n  board: ${the_board}\n"
    assert resolve_chip_mcu(None, raw, "rtl87xx", {"the_board": "bw15"}) == "rtl8720c"
    # The text names another platform than the device's: nothing to read.
    assert resolve_chip_mcu(None, "esp32:\n  board: bw15\n", "rtl87xx") is None


def test_load_device_from_storage_resolves_mcu(tmp_path: Path) -> None:
    bw15 = tmp_path / "bw15.yaml"
    bw15.write_text("esphome:\n  name: bw15\nrtl87xx:\n  board: bw15\n", encoding="utf-8")
    assert load_device_from_storage(bw15).mcu == "rtl8720c"
    assert load_device_from_storage(bw15, shallow=True).mcu == "rtl8720c"


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        # The YAML's own choice wins, as ESPHome spells it.
        ({"nrf52": {"board": "nrf52840dongle", "bootloader": "nrf"}}, "nrf"),
        ({"nrf52": {"board": "xiao_ble", "bootloader": "MCUboot"}}, "mcuboot"),
        # ESPHome's board lookup is case-sensitive; only ``bootloader:`` folds.
        ({"nrf52": {"board": "XIAO_BLE"}}, "mcuboot"),
        # A board the snapshot lists takes its first bootloader.
        ({"nrf52": {"board": "xiao_ble"}}, "adafruit_nrf52_sd140_v7"),
        ({"nrf52": {"board": "adafruit_itsybitsy_nrf52840"}}, "adafruit_nrf52_sd140_v6"),
        # One it does not takes ESPHome's fallback.
        ({"nrf52": {"board": "custom"}}, "mcuboot"),
        ({"nrf52": {}}, "mcuboot"),
        ({"nrf52": {"board": 7}}, "mcuboot"),
    ],
)
def test_resolve_nrf52_bootloader_resolves(config: dict, expected: str) -> None:
    assert resolve_nrf52_bootloader(config, "", "nrf52") == expected


@pytest.mark.parametrize(
    ("config", "platform"),
    [
        # Not nRF52.
        ({"esp32": {"board": "esp32dev"}}, "esp32"),
        # No ``nrf52:`` block to read.
        ({"esphome": {"name": "x"}}, "nrf52"),
        (None, "nrf52"),
    ],
)
def test_resolve_nrf52_bootloader_none(config: Any, platform: str) -> None:
    assert resolve_nrf52_bootloader(config, "", platform) is None


def test_resolve_nrf52_bootloader_resolves_substitutions() -> None:
    subs = {"the_board": "xiao_ble", "bl": "nrf"}
    config = {"nrf52": {"board": "${the_board}"}}
    assert resolve_nrf52_bootloader(config, "", "nrf52", subs) == "adafruit_nrf52_sd140_v7"
    config = {"nrf52": {"board": "custom", "bootloader": "$bl"}}
    assert resolve_nrf52_bootloader(config, "", "nrf52", subs) == "nrf"


def test_resolve_nrf52_bootloader_reads_the_raw_text_without_a_resolved_config() -> None:
    """A shallow scan has no resolved config; the raw text carries the same fields."""
    raw = "nrf52:\n  board: nrf52840dongle\n  bootloader: nrf  # factory\n"
    assert resolve_nrf52_bootloader(None, raw, "nrf52") == "nrf"
    raw = "nrf52:\n  board: xiao_ble\n"
    assert resolve_nrf52_bootloader(None, raw, "nrf52") == "adafruit_nrf52_sd140_v7"
    # The text names another platform than the device's: nothing to read.
    assert resolve_nrf52_bootloader(None, "esp32:\n  board: esp32dev\n", "nrf52") is None


def test_load_device_from_storage_resolves_bootloader(tmp_path: Path) -> None:
    dongle = tmp_path / "dongle.yaml"
    dongle.write_text(
        "esphome:\n  name: dongle\nnrf52:\n  board: nrf52840dongle\n  bootloader: nrf\n",
        encoding="utf-8",
    )
    assert load_device_from_storage(dongle).bootloader == "nrf"
    assert load_device_from_storage(dongle, shallow=True).bootloader == "nrf"
    plug = tmp_path / "bw15.yaml"
    plug.write_text("esphome:\n  name: bw15\nrtl87xx:\n  board: bw15\n", encoding="utf-8")
    assert load_device_from_storage(plug).bootloader is None


def test_load_device_from_storage_resolves_logger_interface(tmp_path: Path) -> None:
    yaml_file = tmp_path / "c3.yaml"
    yaml_file.write_text(
        "esphome:\n  name: c3\nesp32:\n  variant: esp32c3\nlogger:\n",
        encoding="utf-8",
    )
    assert load_device_from_storage(yaml_file).logger_interface == "USB_SERIAL_JTAG"

    silent = tmp_path / "nolog.yaml"
    silent.write_text("esphome:\n  name: nolog\nesp32:\n  variant: esp32c3\n", encoding="utf-8")
    assert load_device_from_storage(silent).logger_interface is None


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_from_storage_family_sidecar_uses_board_snapshot(tmp_path: Path) -> None:
    """A never-compiled sidecar's bare-family platform doesn't shadow the board."""
    yaml_file = tmp_path / "s3.yaml"
    yaml_file.write_text(
        "esphome:\n  name: s3\nesp32:\n  board: esp32-s3-devkitc-1\nlogger:\n",
        encoding="utf-8",
    )
    # Fixture default sidecar carries the bare-family esp_platform ("esp32").
    write_storage_json(tmp_path, "s3.yaml")
    assert load_device_from_storage(yaml_file).logger_interface == "USB_SERIAL_JTAG"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_from_storage_loaded_platforms_dotted(tmp_path: Path) -> None:
    """StorageJSON's slash-separated pairs surface sorted and dotted."""
    yaml_file = tmp_path / "pairs.yaml"
    yaml_file.write_text("esphome:\n  name: pairs\nesp32:\n", encoding="utf-8")
    write_storage_json(
        tmp_path,
        "pairs.yaml",
        overrides={"loaded_platforms": ["time/homeassistant", "ota/esphome"]},
    )
    assert load_device_from_storage(yaml_file).loaded_platforms == [
        "ota.esphome",
        "time.homeassistant",
    ]

    missing = tmp_path / "fresh.yaml"
    missing.write_text("esphome:\n  name: fresh\nesp32:\n", encoding="utf-8")
    assert load_device_from_storage(missing).loaded_platforms == []

    # Pre-2025 sidecar without the key at all (upstream ``.get`` degrade).
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text("esphome:\n  name: legacy\nesp32:\n", encoding="utf-8")
    sidecar = write_storage_json(tmp_path, "legacy.yaml")
    stripped = json.loads(sidecar.read_text(encoding="utf-8"))
    del stripped["loaded_platforms"]
    sidecar.write_text(json.dumps(stripped), encoding="utf-8")
    assert load_device_from_storage(legacy).loaded_platforms == []


@pytest.mark.parametrize(
    "ota",
    [
        [{"platform": "esphome", "allow_partition_access": True}],
        [{"platform": "web_server"}, {"platform": "esphome", "allow_partition_access": True}],
        {"allow_partition_access": True},  # legacy single-mapping form implies esphome
    ],
)
def test_extract_ota_partition_access_true(ota: Any) -> None:
    """``allow_partition_access: true`` on the esphome OTA platform is detected."""
    assert extract_ota_partition_access({"ota": ota}) is True


@pytest.mark.parametrize(
    "config",
    [
        None,
        {},
        {"ota": None},
        {"ota": "not-a-list"},
        {"ota": ["not-a-dict"]},
        {"ota": [{"platform": "esphome"}]},
        {"ota": [{"platform": "esphome", "allow_partition_access": False}]},
        {"ota": [{"platform": "esphome", "allow_partition_access": "true"}]},  # unvalidated draft
        {"ota": [{"platform": "web_server", "allow_partition_access": True}]},
    ],
)
def test_extract_ota_partition_access_false(config: Any) -> None:
    """Missing / other-platform / non-``True`` flags stay off."""
    assert extract_ota_partition_access(config) is False


def test_parse_meta_top_level_comment_does_not_close_esphome_block() -> None:
    """A column-0 ``# Comment: ...`` line doesn't terminate the esphome block."""
    yaml_content = """
esphome:
  name: lamp
# Board: ESP32 dev kit
  friendly_name: Kitchen Lamp
  area: Kitchen
"""
    name, friendly_name, _, area = parse_esphome_meta(yaml_content)
    assert name == "lamp"
    assert friendly_name == "Kitchen Lamp"
    assert area == "Kitchen"


def test_parse_meta_ignores_unknown_esphome_keys_and_their_children() -> None:
    """Unknown sub-blocks under ``esphome:`` don't leak into meta fields."""
    yaml_content = """
esphome:
  name: lamp
  platformio_options:
    board_build.f_cpu: 240000000L
    build_flags:
      - -DSOMETHING
  comment: after-block comment
"""
    name, _, comment, area = parse_esphome_meta(yaml_content)
    assert name == "lamp"
    assert comment == "after-block comment"
    assert area is None


# ----------------------------------------------------------------------
# parse_platform_from_yaml — pure-text scanner
# ----------------------------------------------------------------------


def test_parse_platform_extracts_board_and_variant() -> None:
    """Board + variant nested under an ``esp32:`` block are picked up."""
    yaml_content = """
esp32:
  board: esp32-c3-devkitm-1
  variant: ESP32C3
"""
    assert parse_platform_from_yaml(yaml_content) == (
        "esp32",
        "esp32-c3-devkitm-1",
        "ESP32C3",
    )


def test_parse_platform_resets_in_platform_on_non_platform_key() -> None:
    """A non-platform top-level key after a platform block stops field capture.

    Pin the ``in_platform = False`` reset — without it, a ``board:``
    nested under ``logger:`` (for example) would erroneously be
    treated as the platform's board.
    """
    yaml_content = """
esp32:
  variant: ESP32C3
logger:
  board: not-really-a-board
"""
    platform, pio_board, variant = parse_platform_from_yaml(yaml_content)
    assert platform == "esp32"
    assert variant == "ESP32C3"
    # ``logger.board`` is ignored because the scanner left the platform.
    assert pio_board == ""


def test_parse_platform_strips_quotes() -> None:
    """Quoted ``board:`` / ``variant:`` values are unwrapped."""
    yaml_content = """
esp8266:
  board: "nodemcuv2"
"""
    assert parse_platform_from_yaml(yaml_content) == ("esp8266", "nodemcuv2", "")


def test_parse_platform_recognizes_renamed_rp2_key() -> None:
    """The renamed ``rp2:`` top-level block is detected as a platform."""
    yaml_content = """
rp2:
  board: rpipico
"""
    platform, pio_board, _ = parse_platform_from_yaml(yaml_content)
    assert platform == "rp2"
    assert pio_board == "rpipico"


# ----------------------------------------------------------------------
# detect_platform_from_yaml — scan platform-detection
# ----------------------------------------------------------------------


def test_load_device_from_storage_resolves_config_once_for_packages(tmp_path: Path) -> None:
    """The scan path reuses the merged config: the YAML loads once, not twice."""
    (tmp_path / "board.yaml").write_text("esp32:\n  board: esp32dev\n", encoding="utf-8")
    yaml_file = tmp_path / "ble.yaml"
    yaml_file.write_text(
        "esphome:\n  name: ble\npackages:\n  board: !include board.yaml\n",
        encoding="utf-8",
    )
    with mock.patch(
        "esphome_device_builder.helpers.device_yaml._loading.load_device_yaml",
        wraps=device_yaml.load_device_yaml,
    ) as spy:
        device = load_device_from_storage(yaml_file)
    assert device.target_platform == "esp32"
    assert spy.call_count == 1


def test_load_device_from_storage_shallow_skips_resolved_parse(tmp_path: Path) -> None:
    """``shallow=True`` never parses the resolved config or reads the validated cache."""
    yaml_file = tmp_path / "kitchen.yaml"
    yaml_file.write_text("esphome:\n  name: kitchen\nesp32:\n  board: esp32dev\n", encoding="utf-8")
    with (
        mock.patch(
            "esphome_device_builder.helpers.device_yaml._loading.load_device_yaml",
            side_effect=AssertionError("resolved parse ran in shallow mode"),
        ),
        mock.patch(
            "esphome_device_builder.helpers.device_yaml._loading."
            "compiled_config_has_ota_partition_access",
            side_effect=AssertionError("validated-config read ran in shallow mode"),
        ),
    ):
        device = load_device_from_storage(yaml_file, shallow=True)
    assert device.name == "kitchen"
    assert device.target_platform == "esp32"
    assert device.ota_partition_access is False


def test_load_device_from_storage_shallow_matches_deep_for_inline_meta(tmp_path: Path) -> None:
    """Inline meta and the network fingerprint come from raw text, identical either way."""
    yaml_file = tmp_path / "kitchen.yaml"
    yaml_file.write_text(
        "substitutions:\n"
        "  room: Kitchen\n"
        "esphome:\n"
        "  name: kitchen\n"
        "  friendly_name: ${room} Sensor\n"
        "  comment: window sill\n"
        "  area: kitchen\n"
        "wifi:\n"
        "  use_address: 192.168.1.50\n",
        encoding="utf-8",
    )
    deep = load_device_from_storage(yaml_file)
    shallow = load_device_from_storage(yaml_file, shallow=True, dependencies=deep.dependencies)
    assert shallow.name == deep.name == "kitchen"
    assert shallow.friendly_name == deep.friendly_name == "Kitchen Sensor"
    assert shallow.comment == deep.comment == "window sill"
    assert shallow.area == deep.area == "kitchen"
    assert shallow.content_fingerprint == deep.content_fingerprint != ""


def test_load_device_from_storage_shallow_degrades_package_fields(tmp_path: Path) -> None:
    """Package-contributed blocks wait for the deep load; raw-text fields survive."""
    (tmp_path / "board.yaml").write_text(
        "esp32:\n  board: esp32dev\nmqtt:\n  broker: 10.0.0.5\n", encoding="utf-8"
    )
    yaml_file = tmp_path / "ble.yaml"
    yaml_file.write_text(
        "esphome:\n  name: ble\npackages:\n  board: !include board.yaml\n",
        encoding="utf-8",
    )
    shallow = load_device_from_storage(yaml_file, shallow=True)
    deep = load_device_from_storage(yaml_file)
    assert shallow.name == deep.name == "ble"
    assert shallow.target_platform == ""
    assert deep.target_platform == "esp32"
    assert shallow.uses_mqtt is False
    assert deep.uses_mqtt is True
    assert shallow.directly_referenced_integrations == []
    assert shallow.component_ids == []
    assert {"esphome", "esp32", "mqtt"} <= set(deep.component_ids)


def test_load_device_from_storage_shallow_mqtt_extract_from_raw_text(tmp_path: Path) -> None:
    """An inline ``mqtt:`` block still yields a usable extract without the resolved parse."""
    yaml_file = tmp_path / "kitchen.yaml"
    yaml_file.write_text("esphome:\n  name: kitchen\nmqtt:\n  broker: 10.0.0.5\n", encoding="utf-8")
    device = load_device_from_storage(yaml_file, shallow=True)
    assert device.uses_mqtt is True
    assert device.mqtt_extract is not None
    assert device.mqtt_extract.main_block == {"broker": "10.0.0.5"}
    assert device.mqtt_extract.resolved_block is None
    assert device.mqtt_extract.from_shallow_load is True

    deep = load_device_from_storage(yaml_file)
    assert deep.mqtt_extract is not None
    assert deep.mqtt_extract.from_shallow_load is False


def test_load_device_from_storage_detects_deep_sleep(tmp_path: Path) -> None:
    """A top-level ``deep_sleep:`` block sets ``uses_deep_sleep``; its absence clears it."""
    sleeper = tmp_path / "sleeper.yaml"
    sleeper.write_text(
        "esphome:\n  name: sleeper\ndeep_sleep:\n  sleep_duration: 60s\n", encoding="utf-8"
    )
    assert load_device_from_storage(sleeper).uses_deep_sleep is True

    awake = tmp_path / "awake.yaml"
    awake.write_text("esphome:\n  name: awake\napi:\n", encoding="utf-8")
    assert load_device_from_storage(awake).uses_deep_sleep is False


def test_load_device_from_storage_detects_pending_migrations(tmp_path: Path) -> None:
    """A legacy spelling the migration fold would respell sets ``migration_available``."""
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text(
        "esphome:\n  name: legacy\napi:\n  services:\n    - service: beep\n      then: []\n",
        encoding="utf-8",
    )
    assert load_device_from_storage(legacy).migration_available is True

    clean = tmp_path / "clean.yaml"
    clean.write_text(
        "esphome:\n  name: clean\napi:\n  actions:\n    - action: beep\n      then: []\n",
        encoding="utf-8",
    )
    assert load_device_from_storage(clean).migration_available is False


def test_load_device_from_storage_detects_name_add_mac_suffix(tmp_path: Path) -> None:
    """A truthy ``esphome.name_add_mac_suffix`` sets the flag; false or absent clears it."""
    suffixed = tmp_path / "suffixed.yaml"
    suffixed.write_text("esphome:\n  name: kit\n  name_add_mac_suffix: true\n", encoding="utf-8")
    assert load_device_from_storage(suffixed).name_add_mac_suffix is True

    adopted = tmp_path / "adopted.yaml"
    adopted.write_text(
        "esphome:\n  name: kit-aabbcc\n  name_add_mac_suffix: false\n", encoding="utf-8"
    )
    assert load_device_from_storage(adopted).name_add_mac_suffix is False

    plain = tmp_path / "plain.yaml"
    plain.write_text("esphome:\n  name: plain\n", encoding="utf-8")
    assert load_device_from_storage(plain).name_add_mac_suffix is False

    quoted = tmp_path / "quoted.yaml"
    quoted.write_text('esphome:\n  name: kit\n  name_add_mac_suffix: "enable"\n', encoding="utf-8")
    assert load_device_from_storage(quoted).name_add_mac_suffix is True


def test_load_device_from_storage_detects_mdns_disabled(tmp_path: Path) -> None:
    """A truthy ``mdns.disabled`` sets the flag; absent, false, or bare block clears it."""
    disabled = tmp_path / "disabled.yaml"
    disabled.write_text("esphome:\n  name: quiet\nmdns:\n  disabled: true\n", encoding="utf-8")
    assert load_device_from_storage(disabled).mdns_disabled is True

    enabled = tmp_path / "enabled.yaml"
    enabled.write_text("esphome:\n  name: loud\nmdns:\n  disabled: false\n", encoding="utf-8")
    assert load_device_from_storage(enabled).mdns_disabled is False

    bare = tmp_path / "bare.yaml"
    bare.write_text("esphome:\n  name: bare\nmdns:\napi:\n", encoding="utf-8")
    assert load_device_from_storage(bare).mdns_disabled is False

    absent = tmp_path / "absent.yaml"
    absent.write_text("esphome:\n  name: absent\napi:\n", encoding="utf-8")
    assert load_device_from_storage(absent).mdns_disabled is False

    draft = tmp_path / "draft.yaml"
    draft.write_text("mdns:\n  disabled: yes\nwifi: [broken\n", encoding="utf-8")
    assert load_device_from_storage(draft).mdns_disabled is True


def test_load_device_name_add_mac_suffix_survives_invalid_draft(tmp_path: Path) -> None:
    """The raw-text fallback keeps the flag set when the draft doesn't parse."""
    draft = tmp_path / "draft.yaml"
    draft.write_text(
        "esphome:\n  name: kit\n  name_add_mac_suffix: yes\nwifi: [broken\n", encoding="utf-8"
    )
    assert load_device_from_storage(draft).name_add_mac_suffix is True


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param("esphome:\n  name: a\n  name_add_mac_suffix: true\n", True, id="true"),
        pytest.param("esphome:\n  name: a\n  name_add_mac_suffix: On\n", True, id="on"),
        pytest.param("esphome:\n\n  name_add_mac_suffix: yes\n", True, id="blank_line"),
        pytest.param("esphome:\n  name_add_mac_suffix: false\n", False, id="false"),
        pytest.param(
            "esphome:\n  name: a\nweb_server:\n  name_add_mac_suffix: true\n",
            False,
            id="other_block",
        ),
        pytest.param("esphome:\n  name: a\n", False, id="absent"),
        pytest.param("esphome:\n  name_add_mac_suffix: enabled\n", False, id="enabled_not_truthy"),
        pytest.param("esphome:\n  name_add_mac_suffix: 1\n", False, id="numeric_not_truthy"),
        pytest.param('esphome:\n  name_add_mac_suffix: "true"\n', True, id="quoted_value"),
        pytest.param("esphome:\n  Name_Add_Mac_Suffix: true\n", False, id="cased_key"),
        pytest.param(
            "esphome:\n  name: a\n# note\n  name_add_mac_suffix: true\n",
            True,
            id="column0_comment",
        ),
    ],
)
def test_yaml_has_name_add_mac_suffix(content: str, expected: bool) -> None:
    """The raw scan matches truthy values under ``esphome:`` only."""
    assert yaml_has_name_add_mac_suffix(content) is expected


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        pytest.param(None, False, id="no_config"),
        pytest.param({"esphome": "kit"}, False, id="block_not_dict"),
        pytest.param({"esphome": {"name_add_mac_suffix": True}}, True, id="bool_true"),
        pytest.param({"esphome": {"name_add_mac_suffix": False}}, False, id="bool_false"),
        pytest.param({"esphome": {"name_add_mac_suffix": "enable"}}, True, id="str_enable"),
        pytest.param({"esphome": {"name_add_mac_suffix": "disable"}}, False, id="str_disable"),
        pytest.param({"esphome": {"name_add_mac_suffix": 1}}, False, id="non_bool_scalar"),
        pytest.param({"esphome": {"name_add_mac_suffix": "enabled"}}, False, id="str_enabled"),
        pytest.param({"esphome": {}}, False, id="absent"),
    ],
)
def test_config_name_add_mac_suffix(config: dict | None, expected: bool) -> None:
    """Resolved-config detection accepts bools and ``cv.boolean`` truthy strings."""
    assert config_name_add_mac_suffix(config) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("hf-display", True),
        ("hf_display", True),
        ("node1", True),
        ("ratgdo.esphome", False),
        ("Hf Display", False),
        ("my device", False),
    ],
)
def test_is_valid_esphome_name(value: str, expected: bool) -> None:
    """``esphome.name`` accepts ``[a-z0-9_-]``; other fields (dots/spaces/uppercase) fail."""
    assert _is_valid_esphome_name(value) is expected


def test_is_valid_esphome_name_covers_allowed_name_chars() -> None:
    """The pattern accepts every character ESPHome permits, so it can't drift."""
    assert _is_valid_esphome_name(ALLOWED_NAME_CHARS)


def test_load_device_from_storage_keeps_underscore_name(tmp_path: Path) -> None:
    """An underscore ``esphome.name`` keys the device, not the filename stem."""
    # Filename differs from the name so the stem fallback would shadow a
    # wrongly-rejected name; the underscore name must still win.
    yaml_file = tmp_path / "hf-display-renamed.yaml"
    yaml_file.write_text(
        "esphome:\n  name: hf_display\nesp32:\n  board: esp32dev\n",
        encoding="utf-8",
    )
    device = load_device_from_storage(yaml_file)
    assert device.name == "hf_display"


def test_load_device_from_storage_keeps_underscore_name_under_friendly_slug_file(
    tmp_path: Path,
) -> None:
    """A friendly-name-slug filename doesn't shadow the YAML's underscore ``name``."""
    # A device created from a friendly name lands in ``<slug>.yaml`` while its
    # YAML ``name`` keeps underscores; the real name must win over the slug stem
    # so the rename dialog pre-fills the actual hostname (not a slug it equals).
    yaml_file = tmp_path / "my-esp-device.yaml"
    yaml_file.write_text(
        "esphome:\n  name: my_esp-device_2\n  friendly_name: My ESP Device\n"
        "esp32:\n  board: esp32dev\n",
        encoding="utf-8",
    )
    device = load_device_from_storage(yaml_file)
    assert device.name == "my_esp-device_2"


# ----------------------------------------------------------------------
# extract_directly_referenced_integrations — key walk
# ----------------------------------------------------------------------


def test_extract_directly_referenced_integrations_skips_non_string_keys() -> None:
    """A non-string top-level key (templated / malformed) is skipped, not emitted."""
    config = {"sensor": [{"platform": "dht"}], 1: {"ignored": True}}
    assert device_yaml.extract_directly_referenced_integrations(config) == ["dht", "sensor"]


# ----------------------------------------------------------------------
# _parse_inline_value — comment + quote stripping
# ----------------------------------------------------------------------


def test_parse_inline_value_strips_trailing_comment() -> None:
    """A whitespace-preceded ``#`` is a comment; a mid-scalar ``#`` is a literal."""
    assert _parse_inline_value("my-device  # the device") == "my-device"
    # Quoted values keep an embedded ``#`` literal.
    assert _parse_inline_value('"with #hash"') == "with #hash"
    # An unquoted ``#`` with no leading whitespace is part of the scalar
    # (YAML rule), so it must not truncate the value.
    assert _parse_inline_value("Room#2") == "Room#2"
    assert _parse_inline_value("Living#Room") == "Living#Room"
    # A whitespace-preceded ``#`` (the shape the remainder after ``key:`` takes)
    # is a comment-only value → empty.
    assert _parse_inline_value(" # just a comment") == ""
    # A comment after a *quoted* value is dropped, quotes and all; a ``#``
    # inside the quotes stays literal.
    assert _parse_inline_value('"Test #1"  # Hello') == "Test #1"
    assert _parse_inline_value("'Test #1'  # Hello") == "Test #1"
    assert _parse_inline_value('"with #hash"  # c') == "with #hash"
    # YAML single-quote escape: a doubled ``''`` is a literal ``'``.
    assert _parse_inline_value("'it''s'") == "it's"


def test_parse_inline_value_strips_matched_quotes() -> None:
    """Outer single or double quotes are stripped; mismatched ones aren't."""
    assert _parse_inline_value('"quoted"') == "quoted"
    assert _parse_inline_value("'quoted'") == "quoted"
    # Mismatched quotes are left alone — picking one off would change
    # the user's literal value.
    assert _parse_inline_value("\"mismatched'") == "\"mismatched'"


def test_parse_inline_value_unwinds_single_quote_escape_only() -> None:
    """``''`` is an escape inside single quotes only; double quotes keep it literal."""
    # Single-quoted: each ``''`` collapses to one ``'``.
    assert _parse_inline_value("'it''s'") == "it's"
    assert _parse_inline_value("'a''''b'") == "a''b"
    # Double-quoted: ``''`` is two literal apostrophes — must NOT be unwound.
    assert _parse_inline_value("\"it''s\"") == "it''s"
    assert _parse_inline_value("\"a''''b\"") == "a''''b"
    # Unquoted: nothing to unwind.
    assert _parse_inline_value("plain''text") == "plain''text"


def test_parse_inline_value_leaves_backslash_and_lone_quotes_literal() -> None:
    """No backslash unescaping in either quote style; a lone inner quote stays literal."""
    # Single quotes don't honour ``\`` escapes — the backslash is literal.
    assert _parse_inline_value(r"'a\nb'") == r"a\nb"
    assert _parse_inline_value(r"'C:\path'") == r"C:\path"
    # Double quotes: we deliberately don't unescape ``\n`` etc. (mirrors the
    # frontend), so it stays the two characters.
    assert _parse_inline_value(r'"a\nb"') == r"a\nb"
    # ``\"`` is left literal too — the frontend's stripQuotes doesn't unwind it
    # either, so the round-trip of the backend's own ``_quote('Say "hi"')``
    # (which emits ``"Say \"hi\""``) parses identically on both sides.
    assert _parse_inline_value('"Say \\"hi\\""') == 'Say \\"hi\\"'
    # A lone single quote inside double quotes is literal (no ``''`` escaping).
    assert _parse_inline_value('"it\'s"') == "it's"
    # A double quote inside single quotes is literal.
    assert _parse_inline_value("'say \"hi\"'") == 'say "hi"'


# ----------------------------------------------------------------------
# generate_device_yaml — ESP32 platform branch
# ----------------------------------------------------------------------


def test_generate_yaml_emits_esp32_variant_when_set() -> None:
    """ESP32 board with a variant produces ``variant: <id>`` under the platform.

    The variant line drives ESPHome's chip-specific build path
    (ESP32S3 vs ESP32C3 vs base ESP32). A board with ``variant``
    set but no ``flash_size`` / ``framework`` should still emit
    just the variant line — pin the per-field independence so a
    refactor that consolidated the three ``if``s into one block
    can't silently drop a field.
    """
    board = _make_esp32_board(variant="esp32s3")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")

    assert "esp32:\n  variant: esp32s3\n" in yaml
    # No flash_size / framework lines.
    assert "  flash_size:" not in yaml
    assert "  framework:" not in yaml
    # Bare ``board:`` line is the non-ESP32 fallback — must NOT appear here.
    assert "  board:" not in yaml


def test_generate_yaml_emits_esp32_flash_size_when_set() -> None:
    """``hardware.flash_size`` populated → ``flash_size: <value>`` line emitted.

    The flash-size hint lets ESPHome pick the right partition table
    and OTA layout. Boards with non-default flash (4MB / 8MB / 16MB)
    rely on this round-tripping; a regression that dropped the line
    would silently pick the framework's default and break OTA on
    larger-flash boards.
    """
    board = _make_esp32_board(flash_size="8MB")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")

    assert "  flash_size: 8MB\n" in yaml


def test_generate_yaml_emits_esp32_framework_when_set() -> None:
    r"""``framework`` populated → ``framework:`` block with ``type:`` child.

    Pin the two-line emit (``framework:\n    type: esp-idf``) — a
    refactor that flattened it to ``framework: esp-idf`` would
    produce invalid ESPHome YAML, since ``framework`` expects a
    nested mapping.
    """
    board = _make_esp32_board(framework="esp-idf")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")

    assert "  framework:\n    type: esp-idf\n" in yaml


def test_generate_yaml_omits_esp32_branch_fields_when_unset() -> None:
    """All three ESP32 sub-fields ``None`` → only the bare ``esp32:`` line.

    Pin the negative path: without the per-field ``if`` guards a
    refactor could emit ``variant: None`` / ``flash_size: None``
    which ESPHome would reject at validation time.
    """
    board = _make_esp32_board()  # no variant, flash_size, framework
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")

    assert "esp32:\n\n" in yaml
    assert "variant:" not in yaml
    assert "flash_size:" not in yaml
    assert "framework:" not in yaml


def test_generate_yaml_emits_engineering_sample_for_prerev3_p4() -> None:
    """ES-flagged board → ``engineering_sample: true`` between variant and flash_size.

    Without it esphome defaults ``variant: esp32p4`` to rev3-only firmware
    that faults at the bootloader on pre-rev3 silicon.
    """
    board = _make_esp32_board(
        variant="esp32p4",
        flash_size="32MB",
        framework="esp-idf",
        engineering_sample=True,
    )
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")

    assert "esp32:\n  variant: esp32p4\n  engineering_sample: true\n  flash_size: 32MB\n" in yaml


def test_generate_yaml_omits_engineering_sample_by_default() -> None:
    """Non-ES board → no ``engineering_sample`` line (rev3 P4s must not get it)."""
    board = _make_esp32_board(variant="esp32p4", framework="esp-idf")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")

    assert "engineering_sample" not in yaml


def test_generate_yaml_pins_logger_hardware_uart_when_set() -> None:
    """``logger_hardware_uart`` set → the logger block pins the console UART.

    Boards whose console USB port is a UART bridge (CH343 on UART0) show ROM
    output but no app logs on the chip-default console.
    """
    board = _make_esp32_board(
        variant="esp32p4",
        framework="esp-idf",
        logger_hardware_uart="UART0",
    )
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")

    assert "logger:\n  hardware_uart: UART0\n" in yaml


def test_generate_yaml_leaves_logger_bare_by_default() -> None:
    """No ``logger_hardware_uart`` → bare ``logger:`` (ESPHome's default console)."""
    board = _make_esp32_board(variant="esp32p4", framework="esp-idf")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")

    assert "logger:\n\n" in yaml
    assert "hardware_uart" not in yaml


def test_generate_yaml_emits_all_three_esp32_fields_together() -> None:
    """All three ESP32 sub-fields set → all three lines emit in order.

    Variant first, then flash_size, then framework — the iteration
    order matters because users (and operators reading their
    configs) expect the same shape ESPHome's docs use.
    """
    board = _make_esp32_board(
        variant="esp32s3",
        flash_size="16MB",
        framework="arduino",
    )
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")

    # Verify the three lines appear in the documented order.
    variant_idx = yaml.index("  variant:")
    flash_idx = yaml.index("  flash_size:")
    framework_idx = yaml.index("  framework:")
    assert variant_idx < flash_idx < framework_idx


def test_generate_yaml_emits_explicit_wifi_credentials_when_provided() -> None:
    """``ssid`` non-empty → literal credentials; empty ``ssid`` → ``!secret`` refs.

    The non-empty branch is the wizard path (user typed credentials
    in the form); the empty branch matches what the upstream
    ``esphome wizard`` writes by default. Pin both so a refactor
    that always emitted ``!secret`` would silently break the
    "works without secrets.yaml" path.
    """
    board = _make_esp32_board(variant="esp32")

    # Explicit credentials.
    explicit = generate_device_yaml("kitchen", "Kitchen", board, ssid="MyNetwork", psk="hunter2")
    assert "  ssid: MyNetwork\n" in explicit
    assert "  password: hunter2\n" in explicit
    assert "!secret" not in explicit

    # Empty credentials → !secret references.
    secret = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    assert "  ssid: !secret wifi_ssid\n" in secret
    assert "  password: !secret wifi_password\n" in secret


def test_generate_yaml_omits_wifi_when_board_has_wifi_but_no_secrets() -> None:
    """No literal ssid and no wifi secrets → no ``!secret`` block, network TODO instead."""
    board = _make_esp32_board(variant="esp32")

    out = generate_device_yaml(
        "kitchen", "Kitchen", board, ssid="", psk="", wifi_secrets_available=False
    )

    assert "!secret" not in out
    # Line-anchored: the TODO comment mentions ``wifi:`` / ``api:`` in prose.
    assert "wifi:" not in out.splitlines()
    assert "api:" not in out.splitlines()
    assert "ota:" not in out.splitlines()
    assert "No Wi-Fi secrets are set" in out


def test_generate_yaml_literal_ssid_inlines_regardless_of_secrets() -> None:
    """A literal ssid still inlines even when wifi secrets are absent."""
    board = _make_esp32_board(variant="esp32")

    out = generate_device_yaml(
        "kitchen", "Kitchen", board, ssid="MyNet", psk="pw", wifi_secrets_available=False
    )

    assert "  ssid: MyNet\n" in out
    assert "!secret" not in out
    assert "No Wi-Fi secrets are set" not in out


def test_generate_minimal_stub_yaml_omits_wifi_without_secrets() -> None:
    """Stub with no wifi secrets drops wifi/api/ota and emits a network TODO."""
    out = generate_minimal_stub_yaml("kitchen", "Kitchen Lamp", wifi_secrets_available=False)

    assert "esphome:\n  name: kitchen\n  friendly_name: Kitchen Lamp\n" in out
    assert "esp32:\n  board: esp32dev\n" in out
    assert "!secret" not in out
    assert "wifi:" not in out.splitlines()
    assert "api:" not in out.splitlines()
    assert "ota:" not in out.splitlines()
    assert "No Wi-Fi secrets are set" in out


def test_generate_minimal_stub_yaml_fallback_ap_ssid_respects_byte_cap(tmp_path: Path) -> None:
    label = "Kotłownia Światło"
    (tmp_path / "secrets.yaml").write_text(
        "wifi_ssid: RealNetwork\nwifi_password: RealPassword\n", encoding="utf-8"
    )
    device = tmp_path / "kotlownia-swiatlo.yaml"
    device.write_text(generate_minimal_stub_yaml("kotlownia-swiatlo", label), encoding="utf-8")
    config = yaml_util.load_yaml(device)
    ap_ssid = config["wifi"]["ap"]["ssid"]
    assert config["esphome"]["friendly_name"] == label
    assert ap_ssid == "Kotłownia Świ Fallback Hotspot"
    assert len(ap_ssid.encode("utf-8")) == 32


def test_generate_yaml_secret_refs_resolve_through_esphome_loader(tmp_path: Path) -> None:
    """Empty ssid/psk emit !secret tags ESPHome's loader resolves from secrets.yaml.

    Pins the contract the wizard depends on (it sends empty creds so
    the backend emits real references): a regression that quoted them
    would load as the literal string "!secret wifi_ssid" and silently
    break wifi.
    """
    board = _make_esp32_board(variant="esp32")
    (tmp_path / "secrets.yaml").write_text(
        "wifi_ssid: RealNetwork-7f3a\nwifi_password: RealPass-9b21\n", encoding="utf-8"
    )
    device = tmp_path / "kitchen.yaml"
    device.write_text(
        generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk=""), encoding="utf-8"
    )

    cfg = yaml_util.load_yaml(device)
    assert cfg["wifi"]["ssid"] == "RealNetwork-7f3a"
    assert cfg["wifi"]["password"] == "RealPass-9b21"


def test_generate_yaml_literal_secret_string_stays_a_literal(tmp_path: Path) -> None:
    """A literal "!secret wifi_ssid" ssid is quoted, so the loader keeps it a plain string.

    The devices/create API takes literal credentials; passing the
    magic secret string yields a literal, not a resolved secret, so
    the wizard must send empty rather than the string itself.
    """
    board = _make_esp32_board(variant="esp32")
    (tmp_path / "secrets.yaml").write_text(
        "wifi_ssid: RealNetwork\nwifi_password: RealPass\n", encoding="utf-8"
    )
    device = tmp_path / "kitchen.yaml"
    device.write_text(
        generate_device_yaml(
            "kitchen", "Kitchen", board, ssid="!secret wifi_ssid", psk="!secret wifi_password"
        ),
        encoding="utf-8",
    )

    cfg = yaml_util.load_yaml(device)
    assert cfg["wifi"]["ssid"] == "!secret wifi_ssid"
    assert cfg["wifi"]["password"] == "!secret wifi_password"


@pytest.mark.parametrize(
    ("ssid", "psk"),
    [
        pytest.param("Home #2", "plainpass", id="ssid_space_hash"),
        pytest.param("MyNet", "*secret!", id="psk_leading_indicator"),
        pytest.param("[guest]", "p4ss", id="ssid_leading_bracket"),
        pytest.param("off", "no", id="reserved_words"),
        pytest.param("MyNet", "trailing ", id="psk_trailing_space"),
        pytest.param("key: val", "p4ss", id="ssid_colon_space"),
    ],
)
def test_generate_device_yaml_quotes_wifi_credentials(ssid: str, psk: str) -> None:
    """ssid/psk round-trip through safe-scalar quoting intact."""
    board = _make_esp32_board(variant="esp32")
    text = generate_device_yaml("kitchen", "Kitchen", board, ssid=ssid, psk=psk)

    parsed = yaml.safe_load(text)
    assert parsed["wifi"]["ssid"] == ssid
    assert parsed["wifi"]["password"] == psk


def test_generate_device_yaml_emits_fallback_ap_and_captive_portal() -> None:
    """ESP32 wizard YAML carries the fallback hotspot ssid + a captive_portal block."""
    board = _make_esp32_board(variant="esp32")
    text = generate_device_yaml("kitchen", "Kitchen Lamp", board, ssid="Net", psk="pw")

    parsed = yaml.safe_load(text)
    assert parsed["wifi"]["ap"]["ssid"] == "Kitchen Lamp Fallback Hotspot"
    assert parsed["wifi"]["ap"]["password"]
    assert "captive_portal" in parsed


def test_generate_device_yaml_fallback_ap_password_is_per_device() -> None:
    """The fallback-hotspot psk is freshly generated each call."""
    board = _make_esp32_board(variant="esp32")
    a = yaml.safe_load(generate_device_yaml("k", "K", board, ssid="N", psk="p"))
    b = yaml.safe_load(generate_device_yaml("k", "K", board, ssid="N", psk="p"))
    assert a["wifi"]["ap"]["password"] != b["wifi"]["ap"]["password"]


@pytest.mark.parametrize(
    ("friendly_name", "expected"),
    [
        pytest.param("Kitchen", "Kitchen Fallback Hotspot", id="short_keeps_full_name"),
        pytest.param(
            "Living Room Lamp", "Living Room Lam Fallback Hotspot", id="mid_trims_name_keeps_marker"
        ),
        pytest.param(
            "Living Room Ceiling Light Controller",
            "Living Room Cei Fallback Hotspot",
            id="long_trims_name_keeps_marker",
        ),
        pytest.param("Kotłownia Światło", "Kotłownia Świ Fallback Hotspot", id="polish_name"),
        pytest.param("Café", "Café Fallback Hotspot", id="short_unicode_name"),
        pytest.param("abcdefghijk🟨", "abcdefghijk🟨 Fallback Hotspot", id="exact_byte_limit"),
        pytest.param("abcdefghijklmn🟨", "abcdefghijklmn Fallback Hotspot", id="split_emoji"),
        pytest.param("灯灯灯灯灯灯", "灯灯灯灯灯 Fallback Hotspot", id="three_byte_characters"),
    ],
)
def test_generate_device_yaml_fallback_ap_ssid_respects_32_byte_cap(
    friendly_name: str, expected: str
) -> None:
    """Preserve the fallback marker within the 32-byte UTF-8 limit."""
    board = _make_esp32_board(variant="esp32")
    text = generate_device_yaml("dev", friendly_name, board, ssid="Net", psk="pw")
    ap_ssid = yaml.safe_load(text)["wifi"]["ap"]["ssid"]
    assert ap_ssid == expected
    assert len(ap_ssid.encode("utf-8")) <= 32
    assert ap_ssid.endswith("Fallback Hotspot")


# ---------------------------------------------------------------------------
# generate_device_yaml — wifi-block inference for boards without an
# explicit ``connectivity`` claim. Preempts the silent generation of
# a ``wifi:`` block on chips that have no native Wi-Fi PHY (the
# original report: ESP32-H2 picked up ``WiFi requires component
# esp32_hosted on ESP32H2`` from ESPHome's validator).
# ---------------------------------------------------------------------------


def _make_board(
    *,
    platform: Platform,
    variant: str | None = None,
    pio_board: str = "",
    connectivity: list[Connectivity] | None = None,
) -> BoardCatalogEntry:
    """Minimal ``BoardCatalogEntry`` for the wifi-inference tests.

    ``connectivity=None`` produces a board whose ``hardware``
    object is present but its ``connectivity`` list is empty —
    the case the inference path covers. Tests that want to pin
    the explicit-claim short-circuit pass a list directly.
    """
    return BoardCatalogEntry(
        id=f"{platform.value}-test",
        name=f"{platform.value} Test",
        description="",
        manufacturer="Test",
        esphome=BoardEsphomeConfig(
            platform=platform,
            board=pio_board,
            variant=variant,
        ),
        hardware=BoardHardware(connectivity=connectivity or []),
    )


@pytest.mark.parametrize(
    ("board", "expect_fallback"),
    [
        pytest.param(_make_board(platform=Platform.ESP32, variant="esp32c3"), True, id="esp32c3"),
        pytest.param(
            _make_board(platform=Platform.RP2, pio_board="rpipicow"), True, id="rp2040_picow"
        ),
        pytest.param(
            _make_board(platform=Platform.ESP32, variant="esp32h2"),
            False,
            id="esp32h2_no_wifi",
        ),
        # Wi-Fi claimed off the captive_portal allowlist: wifi block is
        # emitted, fallback withheld (a bare ``ap:`` can't recover creds).
        pytest.param(
            _make_board(platform=Platform.NRF52, connectivity=[Connectivity.WIFI]),
            False,
            id="wifi_without_captive_portal_support",
        ),
    ],
)
def test_generate_device_yaml_fallback_recovery_by_platform(
    board: BoardCatalogEntry, expect_fallback: bool
) -> None:
    """Fallback hotspot + ``captive_portal:`` emitted only where esphome supports captive_portal."""
    text = generate_device_yaml("dev", "Dev Board", board, ssid="Net", psk="pw")
    lines = text.splitlines()
    assert ("  ap:" in lines) is expect_fallback
    assert ("captive_portal:" in lines) is expect_fallback


def test_generate_yaml_omits_wifi_for_esp32h2_without_explicit_connectivity() -> None:
    """ESP32-H2 with no connectivity claim → no ``wifi:`` block.

    The H2's radio supports IEEE 802.15.4 + BLE only — using
    ``wifi:`` requires the ``esp32_hosted`` co-processor, and
    ESPHome rejects a plain ``wifi:`` block with
    ``"WiFi requires component esp32_hosted on ESP32H2"``. The
    inference walks ESPHome's own ``NO_WIFI_VARIANTS`` list so a
    future no-Wi-Fi variant added upstream is picked up
    automatically.
    """
    board = _make_board(platform=Platform.ESP32, variant="esp32h2")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    assert "wifi:" not in yaml


def test_generate_yaml_omits_api_and_ota_for_no_wifi_board() -> None:
    """No-Wi-Fi board → no top-level ``api:`` and no top-level ``ota:`` block.

    Both components declare ``DEPENDENCIES=["network"]``, and the
    wizard doesn't emit a ``network``-providing component
    (``ethernet:`` / ``openthread:`` / ``host:``) for non-Wi-Fi
    boards. Without this guard the generated YAML fails validation
    with "Component api requires component network." for every H2 /
    P4 / plain Pico the user picks. Pin the omission so a
    regression that re-enabled the unconditional emit shows up
    here. Match against the line-anchored top-level form rather
    than a bare substring — the TODO comment mentions ``api:`` /
    ``ota:`` in backticks so naive ``"api:" not in yaml`` would
    false-positive on the guidance text.
    """
    board = _make_board(platform=Platform.ESP32, variant="esp32h2")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    lines = yaml.splitlines()
    assert "api:" not in lines
    assert "ota:" not in lines


def test_generate_yaml_no_wifi_board_emits_network_todo_comment() -> None:
    """Wizard leaves a hint pointing the user at network options.

    When ``api:`` / ``ota:`` are skipped the user might not realise
    why; the comment block names the candidate network components
    (``openthread:`` / ``ethernet:`` / ``esp32_hosted:``) so they
    have a starting point. Pin a couple of stable substrings so a
    rewording that drops the guidance entirely surfaces here.
    """
    board = _make_board(platform=Platform.ESP32, variant="esp32h2")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    assert "no native Wi-Fi" in yaml
    assert "network" in yaml


def test_generate_yaml_nrf52_emits_mcumgr_ota_todo_comment() -> None:
    """nRF52 gets the ``zephyr_mcumgr`` OTA hint, not the ESP32 network options."""
    board = _make_board(platform=Platform.NRF52, pio_board="xiao_ble")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    lines = yaml.splitlines()
    assert "api:" not in lines
    assert "ota:" not in lines
    assert "#   - platform: zephyr_mcumgr" in lines
    assert "openthread:" in yaml
    assert "esp32_hosted" not in yaml
    assert "no native Wi-Fi" not in yaml


def test_generate_yaml_keeps_api_and_ota_for_wifi_board() -> None:
    """Wi-Fi board → ``api:`` and ``ota:`` blocks both still emitted.

    The no-network guard above must not regress the happy path —
    every ESP32 / ESP8266 / Pico-W config keeps the api +
    encryption + ota blocks the wizard always produced.
    """
    board = _make_board(platform=Platform.ESP32, variant="esp32c3")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    lines = yaml.splitlines()
    assert "api:" in lines
    assert "ota:" in lines
    assert "  - platform: esphome" in yaml


def test_generate_yaml_emits_wifi_for_esp32c3_without_explicit_connectivity() -> None:
    """ESP32-C3 with no connectivity claim → ``wifi:`` block emitted.

    Catches the regression class where the inference is too eager
    and treats every empty-connectivity board as no-Wi-Fi —
    contributors adding a new generic ESP32 variant manifest
    without spelling out the connectivity list still get a
    compilable basic config.
    """
    board = _make_board(platform=Platform.ESP32, variant="esp32c3")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    assert "wifi:" in yaml


def test_generate_yaml_omits_wifi_for_plain_rp2040_pico() -> None:
    """RP2040 ``rpipico`` board → no ``wifi:`` block.

    The plain Pico has no CYW43; only the W variants do. The
    inference reads ``esphome.components.rp2.boards.BOARDS`` so
    we don't carry a hand-maintained list parallel to upstream.
    """
    board = _make_board(platform=Platform.RP2, pio_board="rpipico")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    assert "wifi:" not in yaml


def test_generate_yaml_emits_wifi_for_rp2040_pico_w() -> None:
    """RP2040 ``rpipicow`` board → ``wifi:`` block emitted.

    Pin the positive RP2040 case so a regression in the upstream
    BOARDS lookup (typo in the key, accidentally querying ``mcu``
    instead of ``wifi``, etc.) surfaces here.
    """
    board = _make_board(platform=Platform.RP2, pio_board="rpipicow")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    assert "wifi:" in yaml


def test_generate_yaml_emits_wifi_for_esp8266_without_explicit_connectivity() -> None:
    """ESP8266 with no connectivity claim → ``wifi:`` block emitted.

    Pins the catch-all "Wi-Fi-first platform" branch of the
    inference (anything not ESP32 / RP2040 / nrf52). ESP8266
    always has Wi-Fi natively; same for bk72xx / rtl87xx /
    ln882x. A regression that flipped the catch-all to "no Wi-Fi"
    would silently break every ESP8266 board the wizard touches.
    """
    board = _make_board(platform=Platform.ESP8266, pio_board="esp01_1m")
    yaml = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    assert "wifi:" in yaml


def test_generate_yaml_explicit_connectivity_overrides_inference() -> None:
    """Manifest-supplied ``connectivity`` wins over the inference, gated on a real radio.

    A product that ships an integrated co-processor opts in by listing
    ``wifi`` in its manifest AND supplying the radio component through
    *defaults* — the claim alone must not emit a ``wifi:`` block the
    chip can't validate. An ESP32 board that's wired without a Wi-Fi
    antenna opts out by listing only ``ethernet``.
    """
    # Inference says no wifi (H2 in NO_WIFI_VARIANTS); the claim plus a
    # radio provider in defaults wins.
    h2_with_wifi = _make_board(
        platform=Platform.ESP32,
        variant="esp32h2",
        connectivity=[Connectivity.WIFI],
    )
    hosted = _hosted_defaults()
    yaml = generate_device_yaml(
        "kitchen", "Kitchen", h2_with_wifi, ssid="", psk="", defaults=hosted
    )
    assert "wifi:" in yaml

    # The claim without the radio falls back to the no-network TODO.
    yaml = generate_device_yaml("kitchen", "Kitchen", h2_with_wifi, ssid="", psk="")
    assert "wifi:" not in yaml.splitlines()

    # Inference says wifi (plain ESP32), explicit ethernet-only opts out.
    eth_only = _make_board(
        platform=Platform.ESP32,
        variant="esp32",
        connectivity=[Connectivity.ETHERNET],
    )
    yaml = generate_device_yaml("kitchen", "Kitchen", eth_only, ssid="", psk="")
    assert "wifi:" not in yaml


# ---------------------------------------------------------------------------
# generate_device_yaml — default_components emission
# ---------------------------------------------------------------------------


def test_generate_device_yaml_with_no_defaults_arg_unchanged() -> None:
    """Omitting *defaults* preserves the pre-feature output shape."""
    board = _make_esp32_board()
    out = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="")
    # No extra top-level blocks past the baseline (esphome / esp32 /
    # logger / api / ota / wifi).
    assert "web_server" not in out
    assert "switch:" not in out


@pytest.mark.xdist_group("catalog")
async def test_generate_device_yaml_for_apollo_esk_1_includes_default_blocks(
    session_component_catalog: Any,
) -> None:
    """The apollo-esk-1 board's ``default_components`` land in fresh YAML.

    End-to-end against the real catalog + real manifest: the
    starter kit declares ``default_components: [accessory_power,
    web_server]`` and both must appear in the generated YAML
    body so a freshly created device boots with the FPC accessory
    rail latched on (so the AHT20 / battery monitor work) and
    the built-in web dashboard available without any clicks.
    """
    board = await session_component_catalog._db.boards.get_board(board_id="apollo-esk-1")
    assert board is not None
    defaults = await session_component_catalog.resolve_default_components(board)
    out = generate_device_yaml("starter", "Starter Kit", board, ssid="", psk="", defaults=defaults)
    # accessory_power → switch.gpio with the locked pin / ALWAYS_ON
    # restore_mode / setup_priority preset from featured_components.
    assert "switch:" in out
    assert "platform: gpio" in out
    assert "pin: 4" in out
    assert "restore_mode: ALWAYS_ON" in out
    # web_server is a bare catalog id (no featured-component entry)
    # → emits a minimal top-level block.
    assert "web_server:" in out


@pytest.mark.xdist_group("catalog")
async def test_resolve_default_components_falls_through_to_catalog_id(
    session_component_catalog: Any,
) -> None:
    """Bare catalog ids resolve when no featured-component matches.

    Pin the two-step lookup: a string that doesn't match any
    ``featured_components.id`` on the same board falls through to
    a catalog ``component_id`` resolution. ``web_server`` on
    apollo-esk-1 is the live case driving this branch.
    """
    board = await session_component_catalog._db.boards.get_board(board_id="apollo-esk-1")
    assert board is not None
    pairs = await session_component_catalog.resolve_default_components(board)
    component_ids = [c.id for c, _ in pairs]
    assert "web_server" in component_ids
    # accessory_power resolves through the featured path, so the
    # underlying component is switch.gpio (not the featured id).
    assert "switch.gpio" in component_ids


@pytest.mark.xdist_group("catalog")
async def test_resolve_default_components_carries_inline_fields(
    session_component_catalog: Any,
) -> None:
    """The object-form's ``fields:`` overrides flow into the resolved pair.

    apollo-esk-1's ``default_components`` declares ``web_server``
    with ``fields: { version: '3' }``. The resolver must carry
    that override through to the ``(component, fields)`` tuple so
    the emitter writes ``version: '3'`` into the YAML body
    (catalog default is ``'2'``).
    """
    board = await session_component_catalog._db.boards.get_board(board_id="apollo-esk-1")
    assert board is not None
    pairs = await session_component_catalog.resolve_default_components(board)
    web = next((fields for component, fields in pairs if component.id == "web_server"), None)
    assert web is not None
    assert web.get("version") == "3"


@pytest.mark.xdist_group("catalog")
async def test_resolve_default_components_skips_unknown_id_with_warning(
    session_component_catalog: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unknown ids skip with a warning rather than raising.

    The manifest validator (``script/validate_definitions.py``) is
    the contract that keeps unknown refs from reaching runtime —
    but a synthetic / hand-mutated ``BoardCatalogEntry`` could
    still feed an unknown id to the resolver. Skip-with-warning
    keeps the wizard from blowing up on what's almost always a
    config drift between the manifest and the component catalog.
    """
    board = deepcopy(await session_component_catalog._db.boards.get_board(board_id="apollo-esk-1"))
    assert board is not None
    board.default_components = [DefaultComponent(id="not_a_real_component")]
    with caplog.at_level(logging.WARNING):
        pairs = await session_component_catalog.resolve_default_components(board)
    assert pairs == []
    assert any("not_a_real_component" in rec.getMessage() for rec in caplog.records)


async def test_resolve_default_components_skips_featured_with_missing_body(
    session_component_catalog: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A featured ref whose body file vanished mid-flight skips with a warning.

    Bodies hydrate lazily through ``_load_bodies``; if a per-id file
    is deleted (or the catalog is mid-regen), the resolver should log
    and skip rather than reach into ``None``. Synthesized by stubbing
    ``_load_bodies`` to drop the featured underlying from the result.
    """
    board = deepcopy(await session_component_catalog._db.boards.get_board(board_id="apollo-esk-1"))
    assert board is not None
    original_load = session_component_catalog._load_bodies

    async def partial_load(component_ids: Any) -> Any:
        # Drop the featured path's underlying; let the catalog-id
        # fallback (web_server) still resolve so the warning isn't
        # swamped by the fallback's own warning.
        bodies = await original_load(component_ids)
        bodies.pop("switch.gpio", None)
        return bodies

    monkeypatch.setattr(session_component_catalog, "_load_bodies", partial_load)
    with caplog.at_level(logging.WARNING):
        pairs = await session_component_catalog.resolve_default_components(board)
    # Featured ref skipped; web_server (catalog fallback) still resolves.
    assert any(c.id == "web_server" for c, _ in pairs)
    assert not any(c.id == "switch.gpio" for c, _ in pairs)
    assert any("has no body" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# Fallback wifi-helpers — exercise the pure-Python implementations the
# inference falls back on when upstream esphome doesn't ship the new
# ``wifi.variant_has_wifi`` / ``rp2040.board_id_has_wifi`` helpers
# (esphome/esphome#16300). Direct calls so the fallback's correctness
# gets pinned even on a CI run that imported the upstream helpers and
# is therefore exercising the new path through ``_infer_native_wifi``.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        # ESP32: variants with native PHY → True; H2 / P4 → False;
        # upper-case round-trips (upstream stores the tags
        # uppercased).
        ({"platform": "esp32", "variant": "esp32"}, True),
        ({"platform": "esp32", "variant": "esp32s3"}, True),
        ({"platform": "esp32", "variant": "esp32c3"}, True),
        ({"platform": "esp32", "variant": "esp32c6"}, True),
        ({"platform": "esp32", "variant": "esp32h2"}, False),
        ({"platform": "esp32", "variant": "esp32p4"}, False),
        ({"platform": "esp32", "variant": "ESP32H2"}, False),
        ({"platform": "esp32", "variant": None}, True),
        # RP2: W variants in upstream's BOARDS table → True;
        # plain Pico / XIAO / etc. → False; unknown ids fail open.
        ({"platform": "rp2", "board": "rpipicow"}, True),
        ({"platform": "rp2", "board": "rpipico2w"}, True),
        ({"platform": "rp2", "board": "rpipico"}, False),
        ({"platform": "rp2", "board": "seeed_xiao_rp2040"}, False),
        ({"platform": "rp2", "board": "not-a-real-board"}, True),
        ({"platform": "rp2", "board": None}, True),
        # Wi-Fi-first families default to True regardless of board /
        # variant; nRF52 is BLE-only; ``host`` compiles ESPHome to a
        # host binary with no radio at all; unknown platforms fail
        # closed so a future ESPHome platform missed here doesn't
        # silently emit a wifi: block the new platform's component
        # would reject.
        ({"platform": "esp8266"}, True),
        ({"platform": "bk72xx"}, True),
        ({"platform": "rtl87xx"}, True),
        ({"platform": "ln882x"}, True),
        # ``libretiny`` is the legacy umbrella key for the bk72xx /
        # rtl87xx / ln882x families and counts as Wi-Fi-first.
        ({"platform": "libretiny"}, True),
        ({"platform": "nrf52"}, False),
        ({"platform": "host"}, False),
        ({"platform": "not-a-real-platform"}, False),
    ],
)
def test_has_native_wifi(kwargs: dict, expected: bool) -> None:
    """Pin the wifi-capability dispatcher across every platform branch."""
    assert _has_native_wifi(**kwargs) is expected


def test_infer_native_wifi_routes_through_module_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_infer_native_wifi`` dispatches through the ``_has_native_wifi`` module attr.

    Pin the indirection so a regression that re-inlined the lookup against
    ``_ESP32_NO_WIFI_VARIANTS`` / ``_RP2040_NO_WIFI_BOARDS`` surfaces here.
    """
    calls: list[dict] = []

    def _stub(**kwargs: object) -> bool:
        calls.append(kwargs)
        return False

    monkeypatch.setattr(device_yaml._generation, "_has_native_wifi", _stub)

    esp32_board = _make_board(platform=Platform.ESP32, variant="esp32c3")
    rp2040_board = _make_board(platform=Platform.RP2, pio_board="rpipicow")

    assert device_yaml._infer_native_wifi(esp32_board) is False
    assert device_yaml._infer_native_wifi(rp2040_board) is False

    assert calls == [
        {"platform": "esp32", "board": "", "variant": "esp32c3"},
        {"platform": "rp2", "board": "rpipicow", "variant": None},
    ]


def test_has_native_wifi_logic_matches_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin ``_has_native_wifi`` to esphome's inference over esphome's no-wifi set and variants."""
    from esphome.components.esp32.const import VARIANTS  # noqa: PLC0415
    from esphome.components.wifi import (  # noqa: PLC0415
        NO_WIFI_VARIANTS,
        has_native_wifi,
    )

    monkeypatch.setattr(
        device_yaml._generation,
        "_ESP32_NO_WIFI_VARIANTS",
        frozenset(v.lower() for v in NO_WIFI_VARIANTS),
    )
    for variant in VARIANTS:
        assert device_yaml._has_native_wifi(platform="esp32", variant=variant) == has_native_wifi(
            platform="esp32", variant=variant
        )
    for platform in device_yaml._generation._WIFI_FIRST_PLATFORMS:
        assert device_yaml._has_native_wifi(platform=platform) == has_native_wifi(platform=platform)


# ---------------------------------------------------------------------------
# load_device_from_storage — read-error / firmware bin / target_platform paths
# ---------------------------------------------------------------------------


@pytest.fixture
def _redirect_ext_storage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point ``ext_storage_path`` at ``tmp_path/.esphome/storage/``.

    The production helper resolves through ``CORE.config_path``,
    which isn't set in isolated tests; the redirect makes
    ``StorageJSON.load(ext_storage_path(filename))`` read the
    sidecar ``write_storage_json`` lays down.
    """
    storage_dir = tmp_path / ".esphome" / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)

    def _ext(configuration: str) -> Path:
        return storage_dir / f"{configuration}.json"

    monkeypatch.setattr(
        "esphome_device_builder.helpers.device_yaml._loading.resolve_storage_path", _ext
    )


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_falls_back_to_empty_yaml_on_read_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An OSError opening the YAML yields an empty-content Device, not a crash."""
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    write_storage_json(tmp_path, "kitchen.yaml")

    real_open = Path.open

    def _failing_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "kitchen.yaml":
            msg = "permission denied"
            raise OSError(msg)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _failing_open)

    device = load_device_from_storage(yaml_path)

    # Empty-string fallback: parser sees no name/friendly/comment,
    # so the loader leans on StorageJSON for those fields.
    assert device.name == "kitchen"  # from StorageJSON.name (write_storage_json default)
    assert device.configuration == "kitchen.yaml"


def test_snapshot_degrades_to_a_bare_stat_when_open_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A present-but-unreadable YAML keeps its mtime with empty content."""
    path = tmp_path / "kitchen.yaml"
    path.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    expected_mtime_ns = path.stat().st_mtime_ns

    real_open = Path.open

    def _denied(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "kitchen.yaml":
            raise PermissionError("denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _denied)
    yaml_stat, yaml_content, _secrets_key = _snapshot_source_files(
        path, path.name, LoadBatch(path.parent)
    )

    assert yaml_content is None
    assert yaml_stat is not None
    assert yaml_stat.st_mtime_ns == expected_mtime_ns


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_resolves_friendly_name_from_packages(tmp_path: Path) -> None:
    """``friendly_name: $room`` resolves against substitutions inside ``packages:``.

    Regression for #917: shared substitutions kept in a package
    file weren't visible to the meta reader, so the dashboard
    rendered ``$room`` (or the raw token) on the device card
    instead of the resolved string.
    """
    (tmp_path / "common.yaml").write_text(
        "substitutions:\n  room: Living Room\n",
        encoding="utf-8",
    )
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "esphome:\n"
        "  name: lamp\n"
        "  friendly_name: $room\n"
        "packages:\n"
        "  common: !include common.yaml\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.friendly_name == "Living Room"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_local_substitution_wins_over_package(tmp_path: Path) -> None:
    """A file-local ``substitutions:`` override beats the package contribution.

    Mirrors esphome's ``do_packages_pass`` precedence; the
    dashboard card matches what the compiler would see.
    """
    (tmp_path / "common.yaml").write_text(
        "substitutions:\n  room: Package Default\n",
        encoding="utf-8",
    )
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "substitutions:\n"
        "  room: Local Override\n"
        "esphome:\n"
        "  name: lamp\n"
        "  friendly_name: $room\n"
        "packages:\n"
        "  common: !include common.yaml\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.friendly_name == "Local Override"


def test_load_device_logger_baud_rate(tmp_path: Path) -> None:
    """A literal ``logger: baud_rate`` surfaces on the device."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "esphome:\n  name: lamp\nlogger:\n  baud_rate: 19200\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.logger_baud_rate == 19200


def test_load_device_ota_partition_access(tmp_path: Path) -> None:
    """esp32 + ``allow_partition_access`` on the esphome OTA platform arms the flag."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "esphome:\n  name: lamp\nota:\n  - platform: esphome\n    allow_partition_access: true\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.ota_partition_access is True


def test_load_device_ota_partition_access_non_esp32(tmp_path: Path) -> None:
    """The flag stays off on non-esp32 platforms (OTA bootloader update is esp32-only)."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "esphome:\n  name: lamp\nota:\n  - platform: esphome\n    allow_partition_access: true\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml", overrides={"core_platform": "esp8266"})

    device = load_device_from_storage(yaml_path)

    assert device.ota_partition_access is False


def test_load_device_ota_partition_access_from_validated_cache(tmp_path: Path) -> None:
    """A flag visible only in the last compile's validated-config cache still arms it."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text("esphome:\n  name: lamp\n", encoding="utf-8")
    write_storage_json(tmp_path, "lamp.yaml")
    cache = tmp_path / ".esphome" / "storage" / "lamp.yaml.validated.yaml"
    cache.write_text(
        "ota:\n- platform: esphome\n  allow_partition_access: true\n",
        encoding="utf-8",
    )

    device = load_device_from_storage(yaml_path)

    assert device.ota_partition_access is True


def test_load_device_ota_partition_access_from_json_cache(tmp_path: Path) -> None:
    """The 2026.8+ JSON cache arms the flag the same way the YAML cache did."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text("esphome:\n  name: lamp\n", encoding="utf-8")
    write_storage_json(tmp_path, "lamp.yaml")
    cache = tmp_path / ".esphome" / "storage" / "lamp.yaml.validated.json"
    cache.write_text(
        json.dumps(
            {
                "v": 1,
                "esphome": "2026.8.0",
                "config": {"ota": [{"platform": "esphome", "allow_partition_access": True}]},
            }
        ),
        encoding="utf-8",
    )

    device = load_device_from_storage(yaml_path)

    assert device.ota_partition_access is True


def test_load_device_ota_partition_access_prefers_newer_json_cache(tmp_path: Path) -> None:
    """With both formats on disk, the newer file decides."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text("esphome:\n  name: lamp\n", encoding="utf-8")
    write_storage_json(tmp_path, "lamp.yaml")
    storage_dir = tmp_path / ".esphome" / "storage"
    stale_yaml = storage_dir / "lamp.yaml.validated.yaml"
    stale_yaml.write_text(
        "ota:\n- platform: esphome\n  allow_partition_access: true\n", encoding="utf-8"
    )
    old = time.time() - 3600
    os.utime(stale_yaml, (old, old))
    fresh_json = storage_dir / "lamp.yaml.validated.json"
    fresh_json.write_text(
        json.dumps({"v": 1, "config": {"ota": [{"platform": "esphome"}]}}), encoding="utf-8"
    )

    device = load_device_from_storage(yaml_path)

    assert device.ota_partition_access is False


def test_load_device_ota_partition_access_cache_without_flag(tmp_path: Path) -> None:
    """A validated cache that never mentions the flag stays off via the raw-text scan."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text("esphome:\n  name: lamp\n", encoding="utf-8")
    write_storage_json(tmp_path, "lamp.yaml")
    cache = tmp_path / ".esphome" / "storage" / "lamp.yaml.validated.yaml"
    cache.write_text("ota:\n- platform: esphome\n", encoding="utf-8")

    device = load_device_from_storage(yaml_path)

    assert device.ota_partition_access is False


def test_load_device_ota_partition_access_cache_unparsable(tmp_path: Path) -> None:
    """A corrupt validated cache mentioning the flag stays off instead of raising."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text("esphome:\n  name: lamp\n", encoding="utf-8")
    write_storage_json(tmp_path, "lamp.yaml")
    cache = tmp_path / ".esphome" / "storage" / "lamp.yaml.validated.yaml"
    cache.write_text("ota: [platform: esphome\nallow_partition_access: true", encoding="utf-8")

    device = load_device_from_storage(yaml_path)

    assert device.ota_partition_access is False


def test_load_device_ota_partition_access_default_off(tmp_path: Path) -> None:
    """An esp32 without the flag reports no partition access."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "esphome:\n  name: lamp\nota:\n  - platform: esphome\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.ota_partition_access is False


def test_load_device_logger_baud_rate_from_substitution(tmp_path: Path) -> None:
    """A ``${var}`` baud resolves through the substitutions pass."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "substitutions:\n"
        "  log_baud: '9600'\n"
        "esphome:\n"
        "  name: lamp\n"
        "logger:\n"
        "  baud_rate: ${log_baud}\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.logger_baud_rate == 9600


def test_load_device_logger_baud_rate_absent(tmp_path: Path) -> None:
    """No ``logger:`` block leaves the baud unset (frontend defaults to 115200)."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text("esphome:\n  name: lamp\n", encoding="utf-8")
    write_storage_json(tmp_path, "lamp.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.logger_baud_rate is None


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_unresolved_comment_defers_to_storage(tmp_path: Path) -> None:
    """An unresolved ``${...}`` comment uses the compiled StorageJSON value."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "substitutions:\n"
        "  device:\n"
        '    comment: "Front Room"\n'
        "esphome:\n"
        "  name: lamp\n"
        "  comment: ${device.comment}\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml", overrides={"comment": "Front Room"})

    device = load_device_from_storage(yaml_path)

    assert device.comment == "Front Room"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_unresolved_friendly_name_defers_to_storage(tmp_path: Path) -> None:
    """An unresolved ``${...}`` friendly_name uses the compiled StorageJSON value."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "substitutions:\n"
        "  device:\n"
        '    friendly_name: "Front Room"\n'
        "esphome:\n"
        "  name: lamp\n"
        "  friendly_name: ${device.friendly_name}\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml", overrides={"friendly_name": "Front Room"})

    device = load_device_from_storage(yaml_path)

    assert device.friendly_name == "Front Room"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_area_from_storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``area`` comes from StorageJSON when the YAML value is unresolved."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "substitutions:\n"
        "  device:\n"
        '    area: "Living Room"\n'
        "esphome:\n"
        "  name: lamp\n"
        "  area: ${device.area}\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml")

    # The pinned esphome's ``_load_impl`` doesn't read ``area`` yet, so
    # simulate the future build output (esphome/esphome#16710) by setting
    # it on the loaded StorageJSON.
    real_load = device_yaml.StorageJSON.load

    def _load_with_area(path: Path) -> Any:
        storage = real_load(path)
        if storage is not None:
            storage.area = "Living Room"
        return storage

    monkeypatch.setattr(device_yaml.StorageJSON, "load", staticmethod(_load_with_area))

    device = load_device_from_storage(yaml_path)

    assert device.area == "Living Room"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_area_from_merge_key_include(tmp_path: Path) -> None:
    """A ``<<: !include`` template's esphome meta resolves before any compile."""
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "s31.yaml").write_text(
        "esphome:\n"
        '  name: "${devicename}"\n'
        '  comment: "${device_description}"\n'
        '  friendly_name: "${friendly_devicename}"\n'
        "  area:\n"
        "    id: ${device_area_id}\n"
        '    name: "${device_area}"\n'
        "esp8266:\n"
        "  board: esp12e\n",
        encoding="utf-8",
    )
    yaml_path = tmp_path / "powermon-dryer.yaml"
    yaml_path.write_text(
        "substitutions:\n"
        '  devicename: "powermon-dryer"\n'
        '  friendly_devicename: "Power Monitor - Dryer"\n'
        '  device_description: "Sonoff S31"\n'
        '  device_area: "Laundry Room"\n'
        '  device_area_id: "laundry_room"\n'
        "<<: !include templates/s31.yaml\n",
        encoding="utf-8",
    )

    device = load_device_from_storage(yaml_path)

    assert device.area == "Laundry Room"
    assert device.name == "powermon-dryer"
    assert device.friendly_name == "Power Monitor - Dryer"
    assert device.comment == "Sonoff S31"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_area_from_package_include(tmp_path: Path) -> None:
    """``esphome.area`` contributed via ``packages:`` resolves without a compile."""
    (tmp_path / "common.yaml").write_text(
        "substitutions:\n"
        '  device_area: "Garage"\n'
        "esphome:\n"
        "  name: opener\n"
        "  area: ${device_area}\n",
        encoding="utf-8",
    )
    yaml_path = tmp_path / "opener.yaml"
    yaml_path.write_text(
        "packages:\n  common: !include common.yaml\n",
        encoding="utf-8",
    )

    device = load_device_from_storage(yaml_path)

    assert device.area == "Garage"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_unresolvable_area_in_include_is_blank_not_token(tmp_path: Path) -> None:
    """A never-compiled dotted ``${device.area}`` in an include stays blank, not a raw token."""
    (tmp_path / "common.yaml").write_text(
        "esphome:\n  name: opener\n  area: ${device.area}\n",
        encoding="utf-8",
    )
    yaml_path = tmp_path / "opener.yaml"
    yaml_path.write_text(
        "substitutions:\n"
        "  device:\n"
        '    area: "Garage"\n'
        "packages:\n  common: !include common.yaml\n",
        encoding="utf-8",
    )

    device = load_device_from_storage(yaml_path)

    assert device.area == ""


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_resolved_yaml_meta_wins_over_storage(tmp_path: Path) -> None:
    """A fully resolved YAML value still beats StorageJSON (immediate edits)."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        "esphome:\n  name: lamp\n  comment: Edited In Editor\n",
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml", overrides={"comment": "Old Compiled"})

    device = load_device_from_storage(yaml_path)

    assert device.comment == "Edited In Editor"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_cleared_comment_not_replaced_by_storage(tmp_path: Path) -> None:
    """An explicitly cleared ``comment: ""`` stays empty, not refilled from storage."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        'esphome:\n  name: lamp\n  comment: ""\n',
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml", overrides={"comment": "Old Compiled"})

    device = load_device_from_storage(yaml_path)

    assert device.comment == ""


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_literal_dollar_comment_is_not_unresolved(tmp_path: Path) -> None:
    """A literal ``$`` that isn't substitution-shaped still wins over storage."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text(
        'esphome:\n  name: lamp\n  comment: "Replaces a $40 sensor"\n',
        encoding="utf-8",
    )
    write_storage_json(tmp_path, "lamp.yaml", overrides={"comment": "Old Compiled"})

    device = load_device_from_storage(yaml_path)

    assert device.comment == "Replaces a $40 sensor"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_records_firmware_bin_mtime_when_present(tmp_path: Path) -> None:
    """``bin_mtime`` is populated when the firmware binary actually exists on disk.

    The mtime drives the ``has_pending_changes`` fallback when
    the canonical config-hash comparison can't run (pre-#16145
    firmware). Pin: a sidecar pointing at an existing binary is
    treated as deployed; an absent binary still leaves the
    branch intact via the ``.exists()`` short-circuit.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    # Lay down a real firmware bin and point StorageJSON at it.
    build_dir = tmp_path / ".esphome" / "build" / "kitchen"
    build_dir.mkdir(parents=True, exist_ok=True)
    firmware_bin = build_dir / "firmware.bin"
    firmware_bin.write_bytes(b"\x00" * 16)
    write_storage_json(tmp_path, "kitchen.yaml", firmware_bin_path=firmware_bin)

    # Pre-existing YAML mtime equal to the bin (both freshly written) +
    # both hashes empty → ``has_pending_changes`` falls back to mtime,
    # and "bin newer than YAML" is False, so the device is in-sync.
    device = load_device_from_storage(yaml_path)

    # The bin mtime path was reached — without it, the loader would
    # treat the device as "never compiled" (bin_mtime=None) and
    # ``has_pending_changes`` would default to True.
    assert device.has_pending_changes is False


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_uses_storage_core_platform_over_yaml(tmp_path: Path) -> None:
    """When StorageJSON carries ``core_platform``, it wins over YAML detection.

    ``core_platform`` is the post-codegen platform key — what
    actually compiled. The YAML's ``esp32:`` / ``esp8266:`` block
    is what the user typed, which can drift from reality if
    ESPHome remapped it during validation. Pin the
    StorageJSON-wins precedence so a regression that
    short-circuited to ``detect_platform_from_yaml`` would
    surface here as the YAML-derived value leaking through.

    Frontend issue #137: the column rendered uppercase
    ``ESP32`` straight from ``StorageJSON.target_platform``
    while uncompiled devices pulled lowercase ``esp32`` from the
    YAML scan. ``core_platform`` is upstream's lowercase platform
    key (added in esphome#9028), always canonical regardless of
    chip variant — so a fleet of mixed compile states now shows
    ``esp32`` end-to-end.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    # YAML says esp32 …
    yaml_path.write_text(
        "esphome:\n  name: kitchen\nesp32:\n  board: esp32-c3-devkitm-1\n",
        encoding="utf-8",
    )
    # … but StorageJSON records rp2 (post-codegen truth).
    # ``core_platform`` is the lowercase platform key upstream
    # writes alongside the uppercase ``target_platform`` chip
    # variant; override both to keep the on-disk shape consistent.
    write_storage_json(
        tmp_path,
        "kitchen.yaml",
        overrides={
            "core_platform": "rp2",
            "esp_platform": "RP2",
            "target_platform": "RP2",
        },
    )

    device = load_device_from_storage(yaml_path)

    assert device.target_platform == "rp2"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_folds_legacy_rp2040_core_platform_to_rp2(tmp_path: Path) -> None:
    """An older esphome's ``core_platform == "rp2040"`` folds to the rp2 catalog key."""
    yaml_path = tmp_path / "pico.yaml"
    yaml_path.write_text(
        "esphome:\n  name: pico\nrp2040:\n  board: rpipico\n",
        encoding="utf-8",
    )
    write_storage_json(
        tmp_path,
        "pico.yaml",
        overrides={
            "core_platform": "rp2040",
            "esp_platform": "RP2040",
            "target_platform": "RP2040",
        },
    )

    device = load_device_from_storage(yaml_path)

    assert device.target_platform == "rp2"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_uses_core_platform_for_esp32_variants(tmp_path: Path) -> None:
    """ESP32 variants land as ``esp32`` (the platform key), not the chip variant.

    ``StorageJSON.target_platform`` is the upstream-canonical
    chip variant (``ESP32S3`` here) — the right level of detail
    for chip-mismatch verification but the wrong level for the
    frontend's PLATFORM column, where the user expects the
    family name (``esp32``) to match the YAML key. The loader
    pulls from ``core_platform`` (lowercase platform key, always
    ``esp32`` for any ESP32 variant) so a heterogeneous ESP32-
    S3/C3 fleet renders consistently against plain ``esp32``
    boards. Variant-level info is still available to chip
    verification, which reads ``StorageJSON.target_platform``
    directly at the firmware-controller call site.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text(
        "esphome:\n  name: kitchen\nesp32:\n  variant: esp32s3\n",
        encoding="utf-8",
    )
    write_storage_json(
        tmp_path,
        "kitchen.yaml",
        overrides={
            "core_platform": "esp32",
            "esp_platform": "ESP32S3",
            "target_platform": "ESP32S3",
        },
    )

    device = load_device_from_storage(yaml_path)

    assert device.target_platform == "esp32"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_falls_back_to_yaml_when_core_platform_missing(tmp_path: Path) -> None:
    """Pre-2025.6 ``StorageJSON`` (no ``core_platform``) falls back to YAML scan.

    ``core_platform`` was added in esphome#9028 (2025.6+). A
    StorageJSON written by an older esphome carries
    ``target_platform`` (uppercase variant) but no
    ``core_platform``. Rather than lowercase the variant
    (which would surface ``esp32s3`` in the column for ESP32-S3
    boards — re-introducing the inconsistency #137 closed), the
    loader falls back to ``detect_platform_from_yaml``, which
    returns the lowercase platform key from the YAML's top-level
    ``esp32:`` / ``esp8266:`` block. Same end value either way.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text(
        "esphome:\n  name: kitchen\nesp32:\n  variant: esp32s3\n",
        encoding="utf-8",
    )
    write_storage_json(
        tmp_path,
        "kitchen.yaml",
        # Pre-2025.6 shape: ``core_platform`` absent, only the
        # uppercase variant in ``target_platform``.
        overrides={
            "core_platform": None,
            "esp_platform": "ESP32S3",
            "target_platform": "ESP32S3",
        },
    )

    device = load_device_from_storage(yaml_path)

    assert device.target_platform == "esp32"


# ---------------------------------------------------------------------------
# load_device_from_storage — labels threading
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_threads_labels_into_device(tmp_path: Path) -> None:
    """The ``labels`` arg lands on ``Device.labels`` as a list.

    The scanner reads the per-device labels list from the metadata
    sidecar and threads it through here; the loader's job is only
    to copy it onto the freshly-built ``Device``. A regression
    that dropped the assignment would empty every device's labels
    list on every reload, masking a working sidecar write.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    write_storage_json(tmp_path, "kitchen.yaml")

    device = load_device_from_storage(yaml_path, labels=("lbl-a", "lbl-b"))

    assert device.labels == ["lbl-a", "lbl-b"]


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_default_labels_is_empty_list(tmp_path: Path) -> None:
    """Omitting ``labels`` produces an empty list (not ``None`` or a tuple).

    The wire shape is ``list[str]``; mashumaro would happily
    serialize a tuple but the frontend expects array semantics.
    Pin: omit the arg → device.labels is exactly ``[]``.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    write_storage_json(tmp_path, "kitchen.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.labels == []
    assert isinstance(device.labels, list)


# ---------------------------------------------------------------------------
# load_device_from_storage — monitor-derived field carry-forward
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_carries_plaintext_confirmation_from_previous(tmp_path: Path) -> None:
    """The empty-string ``api_encryption_active`` ("confirmed plaintext") also carries.

    The tri-state shape (``"…"`` / ``""`` / ``None``) means
    ``""`` is a *positive* observation — mDNS saw the broadcast,
    the ``api_encryption`` TXT was absent, the device is running
    plaintext. Wiping that to ``None`` on reload would re-enter
    the "encryption unknown" UI state and re-trigger the
    "Pending install" path on devices the dashboard has already
    confirmed as plaintext. Falsy guards in the carry-forward
    would silently re-introduce the bug, so the test pins the
    empty-string case explicitly.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    write_storage_json(tmp_path, "kitchen.yaml")

    previous = load_device_from_storage(yaml_path)
    previous.runtime_state.api_encryption_active = ""

    reloaded = load_device_from_storage(yaml_path, previous=previous)

    assert reloaded.runtime_state.api_encryption_active == ""


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_without_previous_defaults_api_encryption_active_to_none(
    tmp_path: Path,
) -> None:
    """First load (no ``previous``) yields the unknown / not-yet-seen sentinel.

    mDNS hasn't reported and the YAML's ``api_encrypted`` flag
    can't tell us what's actually on the wire — ``None`` is the
    correct "trust the YAML until proven otherwise" state.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    write_storage_json(tmp_path, "kitchen.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.runtime_state.api_encryption_active is None


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_without_previous_defaults_active_source_to_unknown(
    tmp_path: Path,
) -> None:
    """First load (no ``previous``) starts at the not-yet-observed sentinel."""
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    write_storage_json(tmp_path, "kitchen.yaml")

    device = load_device_from_storage(yaml_path)

    assert device.runtime_state.active_source is ReachabilitySource.UNKNOWN
    assert device.runtime_state.deployed_identity_live is False


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_carries_runtime_state_from_previous(tmp_path: Path) -> None:
    """The whole monitor-observed ``runtime_state`` survives a rebuild."""
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: kitchen\n", encoding="utf-8")
    write_storage_json(tmp_path, "kitchen.yaml")

    previous = load_device_from_storage(yaml_path)
    previous.runtime_state = DeviceRuntimeState(
        state=DeviceState.ONLINE,
        active_source=ReachabilitySource.MDNS,
        ip_addresses=["192.168.1.42"],
        deployed_version="2025.1.0",
        deployed_config_hash="deadbeef",
        network="ethernet",
        queued_update=True,
        api_encryption_active="Noise_NNpsk0_25519_ChaChaPoly_SHA256",
        deployed_identity_live=True,
    )

    reloaded = load_device_from_storage(yaml_path, previous=previous)

    assert reloaded.runtime_state == previous.runtime_state
    # Fresh copies, so mutating the new device can't reach back into the old.
    assert reloaded.runtime_state is not previous.runtime_state
    assert reloaded.runtime_state.ip_addresses is not previous.runtime_state.ip_addresses


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_api_encrypted_falls_back_to_wire_signal(tmp_path: Path) -> None:
    """A truthy ``api_encryption_active`` carry-forward promotes ``api_encrypted=True``.

    Issue #437: a config that wires encryption via ESPHome's
    Jinja-templated packages leaves the dashboard's
    ``yaml_util.load_yaml`` pass with ``api_encrypted=False``
    because the dashboard doesn't run the Jinja preprocessor.
    The live mDNS broadcast does carry the cipher because the
    firmware really IS running encryption — fold that into
    ``api_encrypted`` at scan time so the flag matches the
    truth-on-the-wire even after a fresh reload throws away the
    previous in-memory ``api_encrypted`` value.

    Drives the scan path (not the mDNS-callback path covered by
    ``test_on_api_encryption_change_promotes_api_encrypted_when_yaml_missed_it``)
    by setting ``previous.runtime_state.api_encryption_active`` to a cipher
    string and reloading; the YAML itself has no ``encryption:``
    block so the YAML signal still says false.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    # No ``api: encryption:`` here — pure plaintext-looking YAML.
    yaml_path.write_text("esphome:\n  name: kitchen\napi:\n", encoding="utf-8")
    write_storage_json(tmp_path, "kitchen.yaml")

    previous = load_device_from_storage(yaml_path)
    assert previous.api_encrypted is False  # YAML signal alone says no
    previous.runtime_state.api_encryption_active = "Noise_NNpsk0_25519_ChaChaPoly_SHA256"

    reloaded = load_device_from_storage(yaml_path, previous=previous)

    assert reloaded.api_encrypted is True
    assert reloaded.runtime_state.api_encryption_active == "Noise_NNpsk0_25519_ChaChaPoly_SHA256"


@pytest.mark.usefixtures("_redirect_ext_storage")
def test_load_device_api_encrypted_stays_false_for_plaintext_wire(tmp_path: Path) -> None:
    """``api_encryption_active=""`` (confirmed plaintext) doesn't flip ``api_encrypted``.

    The empty-string is the "TXT seen, key absent → device
    confirmed plaintext" tri-state signal. Combined with a YAML
    that doesn't declare encryption, the device is unambiguously
    plaintext — the wire-fold-in must not promote
    ``api_encrypted`` just because ``api_encryption_active`` is
    non-null. Pins the boundary between the two falsy values
    (``None`` and ``""``) so future logic that treats them
    interchangeably gets caught here.
    """
    yaml_path = tmp_path / "kitchen.yaml"
    yaml_path.write_text("esphome:\n  name: kitchen\napi:\n", encoding="utf-8")
    write_storage_json(tmp_path, "kitchen.yaml")

    previous = load_device_from_storage(yaml_path)
    previous.runtime_state.api_encryption_active = ""  # mDNS confirmed plaintext

    reloaded = load_device_from_storage(yaml_path, previous=previous)

    assert reloaded.api_encrypted is False
    assert reloaded.runtime_state.api_encryption_active == ""


def test_every_board_body_generates_creatable_platform_block() -> None:
    """Every catalog board generates a platform block ``devices/create`` accepts.

    The esp32 schema needs board-or-variant; every other platform needs
    ``board``. Pins #1486, where esp32 boards carrying only a PIO ``board``
    id (no ``variant``) emitted neither and failed validation.
    """
    offenders: list[str] = []
    for entry in load_board_index():
        board = load_board_body_from_disk(entry.id)
        assert board is not None, entry.id
        # Inline creds keep the YAML ``!secret``-free so it parses standalone.
        config = yaml.safe_load(
            generate_device_yaml("dev", "Dev", board, ssid="ssid", psk="password")
        )
        platform = str(board.esphome.platform)
        block = config.get(platform)
        if not isinstance(block, dict):
            offenders.append(f"{entry.id}: missing `{platform}:` block")
        elif platform == "esp32":
            if not (block.get("board") or block.get("variant")):
                offenders.append(f"{entry.id}: esp32 block has neither board nor variant")
        elif not block.get("board"):
            offenders.append(f"{entry.id}: {platform} block missing board")
    assert not offenders, "boards generate invalid create YAML:\n" + "\n".join(offenders)


@pytest.mark.xdist_group("catalog")
async def test_nested_list_field_presets_render_as_yaml_lists(
    session_component_catalog: Any,
) -> None:
    """Nested-list field presets survive default resolution into parseable YAML.

    ``seeed-xiao-w5500-zwave-proxy`` is the first board presetting
    list-of-mapping fields (``usb_uart.channels``, ``mdns.services``);
    pins that the generation path renders them intact.
    """
    board = await session_component_catalog._db.boards.get_board(
        board_id="seeed-xiao-w5500-zwave-proxy"
    )
    assert board is not None
    defaults = await session_component_catalog.resolve_default_components(board)
    out = generate_device_yaml("zw", "Zw", board, ssid="", psk="", defaults=defaults)
    config = yaml.safe_load(out)
    assert "usb_host" in config
    assert not (config["usb_host"] or {}).get("devices")
    assert config["usb_uart"]["channels"] == [
        {"id": "uch_1", "baud_rate": 115200, "buffer_size": 4096}
    ]
    assert config["zwave_proxy"] == {"id": "zw_proxy", "uart_id": "uch_1"}
    assert config["mdns"]["services"] == [
        {"service": "_zwave", "protocol": "_tcp", "port": 6053, "txt": {"protocol": "esphome"}}
    ]
    assert "{'" not in out
    assert config["ethernet"]["type"] == "W5500"
    assert config["esp32"]["flash_size"] == "16MB"
    assert "wifi" not in config


def _make_package_board(*, ethernet: bool) -> BoardCatalogEntry:
    """Minimal remote-package board; *ethernet* claims the wired network via connectivity."""
    board = _make_esp32_board()
    board.package_import_url = (
        "github://esphome/bluetooth-proxies/olimex/olimex-esp32-poe-iso.yaml@main"
    )
    board.package_name = "esphome.bluetooth-proxy"
    if ethernet:
        board.hardware.connectivity = [Connectivity.ETHERNET]
    return board


@pytest.mark.parametrize(
    ("network", "friendly"),
    [
        pytest.param("wifi", "Proxy 1", id="wifi"),
        pytest.param("ethernet", "Proxy 1", id="ethernet"),
        pytest.param("wifi", None, id="no_friendly"),
    ],
)
def test_generate_adoption_yaml_matches_dashboard_import(
    tmp_path: Path, network: str, friendly: str | None
) -> None:
    """The shared adoption shape stays in lockstep with esphome's ``import_config``.

    ``dashboard_import.import_config`` documents device-builder as a consumer
    of its generated shape; both ``devices/import`` and package-board creates
    emit through :func:`generate_adoption_yaml`, pinned here structurally
    (API keys are random, so normalised before comparing).
    """
    from esphome.components.dashboard_import import import_config  # noqa: PLC0415

    from script._board_import import safe_load_yaml  # noqa: PLC0415

    url = "github://esphome/bluetooth-proxies/olimex/olimex-esp32-poe-iso.yaml@main"
    ours = safe_load_yaml(
        generate_adoption_yaml(
            "proxy-1",
            friendly,
            "esphome.bluetooth-proxy",
            url,
            network_provided=network != "wifi",
            api_encryption_key=generate_api_encryption_key(),
        )
    )
    reference_path = tmp_path / "proxy-1.yaml"
    import_config(
        str(reference_path),
        "proxy-1",
        friendly,
        "esphome.bluetooth-proxy",
        url,
        network=network,
        encryption=True,
    )
    theirs = safe_load_yaml(reference_path.read_text(encoding="utf-8"))
    assert ours["api"]["encryption"]["key"]
    assert theirs["api"]["encryption"]["key"]
    ours["api"]["encryption"]["key"] = theirs["api"]["encryption"]["key"] = "<key>"
    assert ours == theirs


def test_generate_adoption_yaml_variants() -> None:
    """Inline credentials quote through; no secrets drops the block; a given key is spliced in."""
    inline = generate_adoption_yaml(
        "p", "P", "k", "github://x/y.yaml@main", ssid="Net #1", psk="pw", api_encryption_key=None
    )
    assert 'ssid: "Net #1"' in inline
    assert "api:" not in inline
    no_creds = generate_adoption_yaml(
        "p",
        "P",
        "k",
        "github://x/y.yaml@main",
        wifi_secrets_available=False,
        api_encryption_key=None,
    )
    assert "wifi" not in no_creds
    supplied = generate_adoption_yaml(
        "p", "P", "k", "github://x/y.yaml@main", api_encryption_key="K=="
    )
    assert '    key: "K=="' in supplied


def test_board_provides_network_for_package_boards() -> None:
    """A package board's ethernet claim rides on ``hardware.connectivity``."""
    assert board_provides_network(_make_package_board(ethernet=True)) is True
    assert board_provides_network(_make_package_board(ethernet=False)) is False


# ---------------------------------------------------------------------------
# generate_device_yaml — onboard ethernet (network-provider defaults)
# ---------------------------------------------------------------------------


def _make_component(entry_id: str, category: str = ComponentCategory.CORE) -> ComponentCatalogEntry:
    """Minimal ``ComponentCatalogEntry`` for the network-default tests."""
    return ComponentCatalogEntry(id=entry_id, name=entry_id, description="", category=category)


def _hosted_defaults() -> list[tuple[ComponentCatalogEntry, dict[str, Any]]]:
    """``esp32_hosted`` radio-provider default, as ``resolve_default_components`` emits."""
    return [(_make_component("esp32_hosted"), {"variant": "ESP32C6"})]


def test_generate_device_yaml_network_default_suppresses_wifi() -> None:
    """A network-providing default (``ethernet``) drops ``wifi:`` and keeps ``api:`` / ``ota:``.

    The injected network component satisfies the ``network`` dependency,
    so API/OTA emit while Wi-Fi is omitted — and the network block is
    actually present, never API/OTA without a network.
    """
    board = _make_esp32_board()
    defaults = [(_make_component("ethernet"), {"type": "LAN8720"})]
    out = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="", defaults=defaults)
    assert "wifi:" not in out
    assert "ethernet:" in out
    assert "api:" in out
    assert "ota:" in out


def test_generate_device_yaml_non_network_default_keeps_wifi() -> None:
    """A non-network default doesn't satisfy the network dep, so ``wifi:`` stays.

    Pins that dropping ``wifi:`` is keyed on an actual network provider,
    not on the mere presence of *defaults*.
    """
    board = _make_esp32_board()
    defaults = [(_make_component("web_server"), {})]
    out = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="", defaults=defaults)
    assert "wifi:" in out
    assert "web_server:" in out


def test_generate_device_yaml_network_default_wins_over_no_wifi_secrets() -> None:
    """An injected network provider beats the no-Wi-Fi-secrets TODO.

    Pins the interaction between the no-secrets stub path and onboard
    ethernet: a wired board with no Wi-Fi secrets still gets ``ethernet:``
    + ``api:`` / ``ota:``, not the no-network placeholder.
    """
    board = _make_esp32_board()
    defaults = [(_make_component("ethernet"), {"type": "LAN8720"})]
    out = generate_device_yaml(
        "kitchen",
        "Kitchen",
        board,
        ssid="",
        psk="",
        wifi_secrets_available=False,
        defaults=defaults,
    )
    assert "ethernet:" in out
    assert "api:" in out
    assert "wifi:" not in out.splitlines()
    assert "No Wi-Fi secrets are set" not in out


# ---------------------------------------------------------------------------
# generate_device_yaml — esp32_hosted (wifi-radio-provider defaults)
# ---------------------------------------------------------------------------


def test_generate_device_yaml_hosted_radio_enables_wifi_on_p4() -> None:
    """An ``esp32_hosted`` default makes a wifi-claiming P4 emit a real ``wifi:``."""
    board = _make_esp32_board(variant="esp32p4", framework="esp-idf")
    defaults = _hosted_defaults()
    out = generate_device_yaml("kitchen", "Kitchen", board, ssid="net", psk="pw", defaults=defaults)
    assert "wifi:" in out
    assert "esp32_hosted:" in out
    assert "api:" in out
    assert "ota:" in out
    assert "no native Wi-Fi" not in out


def test_generate_device_yaml_hosted_default_appends_firmware_update() -> None:
    """An ``esp32_hosted`` default appends ``http_request:`` and its update entity."""
    board = _make_esp32_board(variant="esp32p4", framework="esp-idf")
    out = generate_device_yaml(
        "kitchen", "Kitchen", board, ssid="net", psk="pw", defaults=_hosted_defaults()
    )

    assert "http_request:\n" in out
    assert (
        "update:\n"
        "  - platform: esp32_hosted\n"
        "    type: http\n"
        "    source: https://esphome.github.io/esp-hosted-firmware/manifest/esp32c6.json\n"
        "    name: C6 Firmware\n"
    ) in out
    # The update block lands after the hosted component it updates.
    assert out.index("esp32_hosted:") < out.index("update:")


def test_generate_device_yaml_hosted_variant_without_firmware_manifest_skips_update() -> None:
    """No published firmware manifest for the variant → no update entity, no dead URL."""
    defaults = [(_make_component("esp32_hosted"), {"variant": "ESP32C3"})]
    board = _make_esp32_board(variant="esp32p4", framework="esp-idf")
    out = generate_device_yaml("kitchen", "Kitchen", board, ssid="net", psk="pw", defaults=defaults)

    assert "http_request:" not in out
    assert "update:" not in out


def test_generate_device_yaml_no_hosted_default_appends_no_update() -> None:
    """Boards without a hosted radio get neither ``http_request:`` nor ``update:``."""
    board = _make_esp32_board(variant="esp32s3", framework="esp-idf")
    out = generate_device_yaml("kitchen", "Kitchen", board, ssid="net", psk="pw")

    assert "http_request:" not in out
    assert "update:" not in out


def test_generate_device_yaml_p4_wifi_claim_without_radio_gets_network_todo() -> None:
    """A wifi-claiming P4 with no radio provider in defaults must not emit ``wifi:``.

    ESPHome rejects a bare ``wifi:`` on NO_WIFI_VARIANTS ("WiFi requires
    component esp32_hosted on ESP32P4"), so the generator falls back to
    the no-network TODO stub instead of an invalid config.
    """
    board = _make_esp32_board(variant="esp32p4", framework="esp-idf")
    out = generate_device_yaml("kitchen", "Kitchen", board, ssid="net", psk="pw")
    lines = out.splitlines()
    assert "wifi:" not in lines
    assert "api:" not in lines
    assert "esp32_hosted:" in out  # named in the TODO hint
    assert "no native Wi-Fi" in out


def test_generate_device_yaml_ethernet_beats_hosted_radio() -> None:
    """Ethernet + hosted defaults emit the wired path with no ``wifi:`` block.

    Upstream ``ethernet`` declares ``CONFLICTS_WITH = ["wifi"]``, so the
    dual-network boards must come out wired-first; the hosted block still
    lands so switching to Wi-Fi is a block swap, not a pin hunt.
    """
    board = _make_esp32_board(variant="esp32p4", framework="esp-idf")
    defaults = [(_make_component("ethernet"), {"type": "IP101"}), *_hosted_defaults()]
    out = generate_device_yaml("kitchen", "Kitchen", board, ssid="", psk="", defaults=defaults)
    assert "ethernet:" in out
    assert "esp32_hosted:" in out
    assert "wifi:" not in out.splitlines()
    assert "api:" in out


def test_generate_device_yaml_hosted_radio_without_secrets_gets_wifi_todo() -> None:
    """A hosted-radio P4 with no credentials gets the no-secrets TODO, not no-network."""
    board = _make_esp32_board(variant="esp32p4", framework="esp-idf")
    defaults = _hosted_defaults()
    out = generate_device_yaml(
        "kitchen",
        "Kitchen",
        board,
        ssid="",
        psk="",
        wifi_secrets_available=False,
        defaults=defaults,
    )
    assert "No Wi-Fi secrets are set" in out
    assert "api:" not in out.splitlines()
    assert "esp32_hosted:" in out.splitlines()


@pytest.mark.parametrize(
    ("flash_size", "expect_flag"),
    [
        pytest.param("32MB", True, id="32MB"),
        pytest.param("16MB", False, id="16MB"),
    ],
)
def test_generate_device_yaml_32mb_flash_enables_idf_experimental(
    flash_size: str, expect_flag: bool
) -> None:
    """32MB flash emits the experimental-features opt-in ESPHome's OTA gate requires."""
    board = _make_esp32_board(flash_size=flash_size, framework="esp-idf")
    out = generate_device_yaml("kitchen", "Kitchen", board, ssid="net", psk="pw")
    assert ("enable_idf_experimental_features: true" in out) is expect_flag
    assert "ota:" in out


@pytest.mark.xdist_group("catalog")
async def test_resolve_network_components_returns_locked_ethernet(
    session_component_catalog: Any,
) -> None:
    """wt32-eth01's onboard-ethernet suggested hardware resolves with locked pins.

    Pins the auto-pull resolver: the board's ``featured_components``
    ethernet entry resolves to the ``ethernet`` catalog component with
    its locked pin presets baked into the fields map.
    """
    board = await session_component_catalog._db.boards.get_board(board_id="wt32-eth01")
    assert board is not None
    pairs = await session_component_catalog.resolve_network_components(board)
    assert len(pairs) == 1
    component, fields = pairs[0]
    assert component.id == "ethernet"
    assert fields["type"] == "LAN8720"
    assert fields["mdc_pin"] == "GPIO23"
    assert fields["clk"] == {"pin": "GPIO0", "mode": "CLK_EXT_IN"}
    assert fields["phy_addr"] == 1


@pytest.mark.xdist_group("catalog")
async def test_resolve_network_components_skips_when_body_missing(
    session_component_catalog: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A network featured ref whose body vanished mid-flight skips with a warning.

    Bodies hydrate lazily; if the ethernet body file is deleted (or the
    catalog is mid-regen), the resolver logs and skips rather than
    reaching into ``None``.
    """
    board = await session_component_catalog._db.boards.get_board(board_id="wt32-eth01")
    assert board is not None

    async def drop_bodies(component_ids: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(session_component_catalog, "_load_bodies", drop_bodies)
    with caplog.at_level(logging.WARNING):
        pairs = await session_component_catalog.resolve_network_components(board)
    assert pairs == []
    assert any("network featured" in rec.getMessage() for rec in caplog.records)


@pytest.mark.xdist_group("catalog")
async def test_generate_device_yaml_wt32_eth01_suppresses_wifi_with_ethernet(
    session_component_catalog: Any,
) -> None:
    """End-to-end: an onboard-ethernet board emits ``ethernet:`` and no ``wifi:``.

    Real catalog + manifest: resolving wt32-eth01's network suggested
    hardware and generating with that network default produces a
    compilable wired-only config (nested ``clk:``, ``api:`` / ``ota:``,
    no Wi-Fi).
    """
    board = await session_component_catalog._db.boards.get_board(board_id="wt32-eth01")
    assert board is not None
    defaults = await session_component_catalog.resolve_network_components(board)
    out = generate_device_yaml("wt32", "WT32", board, ssid="", psk="", defaults=defaults)
    assert "wifi:" not in out
    parsed = yaml.safe_load(out)
    assert parsed["ethernet"]["type"] == "LAN8720"
    assert parsed["ethernet"]["clk"] == {"pin": "GPIO0", "mode": "CLK_EXT_IN"}
    assert parsed["ethernet"]["power_pin"] == "GPIO16"
    assert "api" in parsed
    assert "ota" in parsed


@pytest.mark.xdist_group("catalog")
@pytest.mark.parametrize(
    ("board_id", "clk"),
    [
        pytest.param("wt32-eth01", {"pin": "GPIO0", "mode": "CLK_EXT_IN"}, id="wt32-eth01"),
        pytest.param("esp32-poe-iso", {"pin": "GPIO17", "mode": "CLK_OUT"}, id="esp32-poe-iso"),
        pytest.param("esp32-evb", {"pin": "GPIO0", "mode": "CLK_EXT_IN"}, id="esp32-evb"),
        pytest.param("esp32-gateway", {"pin": "GPIO17", "mode": "CLK_OUT"}, id="esp32-gateway"),
        pytest.param(
            "kincony_kc868_a128", {"pin": "GPIO17", "mode": "CLK_OUT"}, id="kincony_kc868_a128"
        ),
    ],
)
async def test_every_curated_ethernet_board_generates_wired_only_config(
    session_component_catalog: Any,
    board_id: str,
    clk: dict[str, str],
) -> None:
    """Each curated onboard-ethernet board emits its ``ethernet:`` block and no ``wifi:``.

    Pins the hand-curated manifests to their sourced pinouts (a bad edit
    — wrong clk mode/pin — surfaces here) plus one imported board whose
    preset was normalized from legacy ``clk_mode`` at ingest.
    """
    board = await session_component_catalog._db.boards.get_board(board_id=board_id)
    assert board is not None
    defaults = await session_component_catalog.resolve_network_components(board)
    out = generate_device_yaml("dev", "Dev", board, ssid="", psk="", defaults=defaults)
    assert "wifi:" not in out
    parsed = yaml.safe_load(out)
    assert parsed["ethernet"]["type"] == "LAN8720"
    assert parsed["ethernet"]["clk"] == clk
    assert parsed["ethernet"]["mdc_pin"] == "GPIO23"
    assert parsed["ethernet"]["mdio_pin"] == "GPIO18"


def _board(
    *,
    featured: list[str] | None = None,
    default: list[str] | None = None,
    connectivity: list[str] | None = None,
) -> Any:
    """Build a board stub with only the network fields the helpers read."""
    return SimpleNamespace(
        featured_components=[SimpleNamespace(component_id=c) for c in (featured or [])],
        default_components=[SimpleNamespace(id=c) for c in (default or [])],
        package_import_url="",
        hardware=SimpleNamespace(
            connectivity=[SimpleNamespace(value=c) for c in (connectivity or [])]
        ),
    )


def test_board_provides_network_detects_featured_ethernet() -> None:
    assert board_provides_network(_board(featured=["ethernet"])) is True


def test_board_provides_network_detects_bare_default_component() -> None:
    assert board_provides_network(_board(default=["ethernet"])) is True


def test_board_provides_network_false_for_wifi_only_board() -> None:
    assert board_provides_network(_board(featured=["relay"], default=["status_led"])) is False


def test_board_requires_wifi_for_wifi_only_board() -> None:
    """Native Wi-Fi with no onboard network ⇒ Wi-Fi can't be skipped."""
    assert board_requires_wifi(_board(connectivity=["wifi"])) is True


def test_board_requires_wifi_false_when_board_has_onboard_ethernet() -> None:
    """A Wi-Fi board that also has onboard Ethernet uses the wired default."""
    assert board_requires_wifi(_board(connectivity=["wifi"], featured=["ethernet"])) is False


def test_board_requires_wifi_false_for_non_wifi_board() -> None:
    """No native Wi-Fi ⇒ not required (handled by the no-network / Thread path)."""
    assert board_requires_wifi(_board(connectivity=["ethernet"], featured=["ethernet"])) is False


def test_device_to_dict_nests_runtime_state() -> None:
    """The wire payload carries the monitor-observed fields under runtime_state."""
    device = Device(
        name="kitchen",
        friendly_name="Kitchen",
        configuration="kitchen.yaml",
        runtime_state=DeviceRuntimeState(
            state=DeviceState.ONLINE,
            active_source=ReachabilitySource.MDNS,
            deployed_version="2025.1.0",
        ),
    )

    payload = device.to_dict()

    assert payload["runtime_state"]["state"] == "online"
    assert payload["runtime_state"]["active_source"] == "mdns"
    assert payload["runtime_state"]["deployed_version"] == "2025.1.0"
    for flat_key in ("state", "active_source", "deployed_version"):
        assert flat_key not in payload


def test_device_to_dict_sends_the_outage_as_an_age() -> None:
    """The wire carries ``offline_seconds``; the stamp itself is never sent."""
    payload = DeviceRuntimeState(offline_since=time.time() - 7200).to_dict()

    assert "offline_since" not in payload
    assert abs(payload["offline_seconds"] - 7200) < 5


def test_device_to_dict_emits_runtime_state_when_all_default() -> None:
    """An all-default runtime_state still serializes every key; the frontend requires it."""
    payload = Device(
        name="kitchen", friendly_name="Kitchen", configuration="kitchen.yaml"
    ).to_dict()

    assert payload["runtime_state"] == {
        "state": "unknown",
        "active_source": "unknown",
        "ip_addresses": [],
        "offline_seconds": None,
        "deployed_version": "",
        "deployed_config_hash": "",
        "network": "",
        "queued_update": False,
        "api_encryption_active": None,
        "deployed_identity_live": False,
        "ota_signed": False,
    }


def test_secret_bearing_rebuild_compares_equal(tmp_path: Path) -> None:
    """Two loads of a ``!secret`` mqtt device compare equal, so reload suppression engages."""
    yaml_file = tmp_path / "kitchen.yaml"
    yaml_file.write_text(
        "esphome:\n  name: kitchen\nmqtt:\n  broker: 10.0.0.5\n  password: !secret mqtt_pass\n",
        encoding="utf-8",
    )
    assert load_device_from_storage(yaml_file) == load_device_from_storage(yaml_file)


def test_load_device_ota_partition_access_unreadable_cache(tmp_path: Path) -> None:
    """A cache that stats but cannot be read stays off instead of raising."""
    yaml_path = tmp_path / "lamp.yaml"
    yaml_path.write_text("esphome:\n  name: lamp\n", encoding="utf-8")
    write_storage_json(tmp_path, "lamp.yaml")
    # A directory at the cache path: stat succeeds, read_text raises OSError.
    (tmp_path / ".esphome" / "storage" / "lamp.yaml.validated.json").mkdir(parents=True)

    device = load_device_from_storage(yaml_path)

    assert device.ota_partition_access is False


@pytest.mark.parametrize(
    ("yaml_text", "expected"),
    [
        pytest.param("esphome:\n  name: k\n", False, id="plain"),
        pytest.param(
            "packages:\n  v:\n    api:\n\nesphome:\n  name: k\n", False, id="merged_package"
        ),
        pytest.param("packages:\n  v: github://x/y.yaml\n", True, id="unmerged_package"),
        pytest.param("api: !include api.yaml\n", True, id="include_marker"),
        pytest.param("packages:\n  v:\n    api: {}\napi: !remove\n", False, id="removed_key"),
        pytest.param(
            "packages:\n  v:\n    sensor:\n      - id: a\nsensor:\n  - id: !remove a\n",
            True,
            id="removed_list_item",
        ),
        pytest.param("logger: !extend\n", True, id="extend_marker"),
        pytest.param(
            "ota:\n  - platform: esphome\n    encryption: !include api.yaml\n",
            True,
            id="marker_inside_list",
        ),
        pytest.param("ota:\n  - platform: esphome\n    port: 3232\n", False, id="clean_list"),
        pytest.param("api: ${api_block}\n", True, id="substituted_block"),
        pytest.param("ota:\n  - ${ota_item}\n", True, id="substituted_list_item"),
        pytest.param("esphome:\n  name: ${name}\n", False, id="substituted_scalar_inside"),
        pytest.param(": :", True, id="unparsable"),
    ],
)
def test_resolution_incomplete(tmp_path: Path, yaml_text: str, expected: bool) -> None:
    """Deferred markers and unmerged packages read as incomplete; a clean merge does not."""
    (tmp_path / "k.yaml").write_text(yaml_text, encoding="utf-8")
    (tmp_path / "api.yaml").write_text("encryption:\n  key: x\n", encoding="utf-8")
    config = device_yaml.load_device_yaml(tmp_path / "k.yaml")
    assert device_yaml.resolution_incomplete(config) is expected


# ---------------------------------------------------------------------------
# Dependencies: !include / packages / secrets
# ---------------------------------------------------------------------------


def _load_tracked(
    yaml_file: Path, known: tuple[str, ...] | None = None
) -> tuple[dict | None, tuple[str, ...] | None, bool]:
    return load_device_yaml_tracked(
        yaml_file, yaml_file.read_text(encoding="utf-8"), LoadBatch(yaml_file.parent), known
    )


def _write_include_fleet(config_dir: Path) -> Path:
    """Device YAML pulling in a package, a deferred include and a secret."""
    (config_dir / "packages").mkdir()
    (config_dir / "packages" / "common.yaml").write_text(
        "esphome:\n  name: kitchen\napi:\n  encryption:\n    key: !secret api_key\n",
        encoding="utf-8",
    )
    (config_dir / "packages" / "filters.yaml").write_text("- multiply: 2\n", encoding="utf-8")
    (config_dir / "secrets.yaml").write_text("api_key: abc\nunrelated: zzz\n", encoding="utf-8")
    yaml_file = config_dir / "kitchen.yaml"
    yaml_file.write_text(
        "packages:\n  common: !include packages/common.yaml\n"
        "sensor:\n  - platform: template\n    name: x\n"
        "    filters: !include packages/filters.yaml\n",
        encoding="utf-8",
    )
    return yaml_file


# esphome probes ``secrets.yaml`` beside the including file before falling
# back to the config dir, so the package's (absent) sibling is tracked too.
_FLEET_DEPENDENCIES = (
    "packages/common.yaml",
    "packages/filters.yaml",
    "packages/secrets.yaml",
    "secrets.yaml",
)


def test_load_device_yaml_tracked_reports_dependencies(tmp_path: Path) -> None:
    """Packages, deferred includes and the secrets lookup chain all land in the list."""
    config, dependencies, _complete = _load_tracked(_write_include_fleet(tmp_path))

    assert config is not None
    assert dependencies == _FLEET_DEPENDENCIES


def test_load_device_yaml_tracked_resolves_a_templated_include_to_one_file(
    tmp_path: Path,
) -> None:
    """A templated include records the file the substitution selects, not every candidate."""
    (tmp_path / "sensors").mkdir()
    (tmp_path / "sensors" / "dht.yaml").write_text("- platform: dht\n", encoding="utf-8")
    (tmp_path / "sensors" / "bme.yaml").write_text("- platform: bme280\n", encoding="utf-8")
    yaml_file = tmp_path / "kitchen.yaml"
    yaml_file.write_text(
        "substitutions:\n  kind: dht\nsensor: !include sensors/${kind}.yaml\n", encoding="utf-8"
    )

    _, dependencies, complete = _load_tracked(yaml_file)

    assert dependencies == ("sensors/dht.yaml",)
    assert complete


def test_load_device_yaml_tracked_reports_no_list_on_a_first_parse_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A broken file with no list known yet reports no list, and says so in the log."""
    yaml_file = tmp_path / "kitchen.yaml"
    yaml_file.write_text("esphome: [\n", encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        assert _load_tracked(yaml_file) == (None, None, False)

    assert any("Could not parse kitchen.yaml" in r.getMessage() for r in caplog.records)


def test_normalize_dependencies_drops_self_and_data_dir_and_sorts(tmp_path: Path) -> None:
    """Drop the device file and the package cache; relativise inside the dir, dedupe and sort."""
    config_dir = tmp_path / "configs"
    outside = tmp_path / "outside.yaml"

    dependencies = normalize_dependencies(
        config_dir / "kitchen.yaml",
        [
            config_dir / "kitchen.yaml",
            config_dir / "b.yaml",
            config_dir / "packages" / ".." / "packages" / "a.yaml",
            Path(CORE.data_dir) / "packages" / "abcd1234" / "remote.yaml",
            config_dir / ".." / "outside.yaml",
            config_dir / "b.yaml",
        ],
        LoadBatch(tmp_path).data_dir_prefix(),
    )

    assert dependencies == tuple(
        sorted((os.path.normcase(str(outside)), "b.yaml", "packages/a.yaml"))
    )


def test_read_dependency_sources_secrets_contribute_referenced_keys_only(tmp_path: Path) -> None:
    """Only the ``!secret`` names in play digest; secrets never move ``newest_mtime``."""
    yaml_file = _write_include_fleet(tmp_path)
    far_future = time.time() + 10_000
    os.utime(tmp_path / "secrets.yaml", (far_future, far_future))

    sources = read_dependency_sources(
        _FLEET_DEPENDENCIES, yaml_file.read_text(encoding="utf-8"), LoadBatch(tmp_path)
    )

    lines = dict(sources.lines)
    assert lines["secrets.yaml"] == _digest_lines(['api_key: "abc"'])
    assert lines["packages/secrets.yaml"] == ""
    assert lines["packages/filters.yaml"] == _digest_lines(["- multiply: 2"])
    assert sources.newest_mtime is not None
    assert sources.newest_mtime < far_future


def test_load_device_from_storage_unreadable_file_has_no_digest(tmp_path: Path) -> None:
    """A device file that exists but cannot be read yields no digest, not a digest of nothing."""
    (tmp_path / "kitchen.yaml").mkdir()

    device = load_device_from_storage(tmp_path / "kitchen.yaml", shallow=True, dependencies=())

    assert device.content_fingerprint == ""


def test_load_device_yaml_tracked_keeps_the_known_list_when_an_include_fails(
    tmp_path: Path,
) -> None:
    """A templated include that cannot resolve keeps the last known list's files watched."""
    yaml_file = tmp_path / "kitchen.yaml"
    yaml_file.write_text(
        "substitutions:\n  kind: dht\nsensor: !include sensors/${kind}.yaml\n", encoding="utf-8"
    )

    _, dependencies, complete = load_device_yaml_tracked(
        yaml_file, yaml_file.read_text(encoding="utf-8"), LoadBatch(tmp_path), ("sensors/dht.yaml",)
    )

    assert dependencies == ("sensors/dht.yaml",)
    assert not complete


def test_load_device_yaml_tracked_keeps_the_files_opened_when_an_include_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a list known, a failed deferred include pass keeps every file opened before it."""
    yaml_file = _write_include_fleet(tmp_path)
    monkeypatch.setattr(
        "esphome_device_builder.helpers.device_yaml._loading.do_substitution_pass",
        mock.Mock(side_effect=EsphomeError("boom")),
    )

    config, dependencies, _complete = _load_tracked(yaml_file, ())

    assert config is not None
    assert dependencies == tuple(d for d in _FLEET_DEPENDENCIES if d != "packages/filters.yaml")


def test_load_device_yaml_tracked_keeps_the_files_opened_when_a_package_merge_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed package merge yields the unmerged config, the opened files and the known list."""
    yaml_file = _write_include_fleet(tmp_path)
    monkeypatch.setattr(
        "esphome_device_builder.helpers.device_yaml._loading.resolve_packages",
        mock.Mock(side_effect=RuntimeError("boom")),
    )

    config, dependencies, _complete = _load_tracked(yaml_file, ("packages/nested.yaml",))

    assert config is not None
    assert dependencies == tuple(sorted((*_FLEET_DEPENDENCIES, "packages/nested.yaml")))


def test_load_batch_stat_key_uses_the_read_or_a_fresh_stat(tmp_path: Path) -> None:
    """A file read this batch keys on its read; an absent one on ``(0, 0)``; an unread on a stat."""
    (tmp_path / "a.yaml").write_text("x: 1\n", encoding="utf-8")
    (tmp_path / "b.yaml").write_text("y: 2\n", encoding="utf-8")
    batch = LoadBatch(tmp_path)

    read_dependency_sources(("a.yaml", "missing.yaml"), "", batch)

    assert batch.stat_key("a.yaml") == safe_stat_key(tmp_path / "a.yaml")
    assert batch.stat_key("missing.yaml") == (0, 0)
    assert batch.stat_key("b.yaml") == safe_stat_key(tmp_path / "b.yaml")


def test_read_dependency_sources_treats_a_prestatted_absent_secrets_file_as_absent(
    tmp_path: Path,
) -> None:
    """A pre-statted absent secrets file (key ``(0, 0)``) reads nothing and digests empty."""
    batch = LoadBatch(tmp_path)
    assert batch.stat_key("packages/secrets.yaml") == (0, 0)

    sources = read_dependency_sources(("packages/secrets.yaml",), "a: !secret x\n", batch)

    assert sources.lines == [("packages/secrets.yaml", "")]
    assert batch.sources["packages/secrets.yaml"] is None


def test_read_dependency_sources_ignores_commented_and_quoted_secret_references(
    tmp_path: Path,
) -> None:
    """A ``!secret`` in a comment or inside a quoted literal is not a live reference."""
    (tmp_path / "secrets.yaml").write_text("live: a\nunused: b\nquoted: c\n", encoding="utf-8")
    content = 'ssid: !secret live\n# password: !secret unused\nliteral: "!secret quoted"\n'

    sources = read_dependency_sources(("secrets.yaml",), content, LoadBatch(tmp_path))

    assert dict(sources.lines)["secrets.yaml"] == _digest_lines(['live: "a"'])


def test_read_dependency_sources_matches_quoted_and_flow_style_secret_references(
    tmp_path: Path,
) -> None:
    """``!secret "name"``, ``{key: !secret name}`` and a quoted name with spaces all resolve."""
    (tmp_path / "secrets.yaml").write_text(
        '"quoted": 1\nflow: 2\nwifi password: 3\nunused: 4\n', encoding="utf-8"
    )
    content = "a: !secret \"quoted\"\nb: {x: !secret flow}\nc: !secret 'wifi password'\n"

    sources = read_dependency_sources(("secrets.yaml",), content, LoadBatch(tmp_path))

    assert dict(sources.lines)["secrets.yaml"] == _digest_lines(
        ["flow: 2", "quoted: 1", "wifi password: 3"]
    )


@pytest.mark.parametrize(
    "secrets_text",
    ["shared: &pw old\nwifi_password: *pw\n", "{wifi_password: old}\n"],
    ids=["alias", "flow-mapping"],
)
def test_read_dependency_sources_digests_resolved_secret_values(
    tmp_path: Path, secrets_text: str
) -> None:
    """An alias target or a flow-style secrets mapping digests the value esphome resolves."""
    secrets = tmp_path / "secrets.yaml"
    secrets.write_text(secrets_text, encoding="utf-8")
    content = "p: !secret wifi_password\n"

    before = read_dependency_sources(("secrets.yaml",), content, LoadBatch(tmp_path))
    secrets.write_text(secrets_text.replace("old", "new"), encoding="utf-8")
    bump_mtime(secrets)
    after = read_dependency_sources(("secrets.yaml",), content, LoadBatch(tmp_path))

    assert dict(before.lines)["secrets.yaml"] == _digest_lines(['wifi_password: "old"'])
    assert dict(after.lines)["secrets.yaml"] == _digest_lines(['wifi_password: "new"'])


@pytest.mark.parametrize(
    ("secrets_text", "digests"),
    [
        pytest.param("- a\n- b\n", False, id="not-a-mapping"),
        pytest.param("wifi_password: !lambda 'return 1;'\n", True, id="esphome-tag"),
    ],
)
def test_read_dependency_sources_secrets_parse_edge_cases(
    tmp_path: Path, secrets_text: str, digests: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """A non-mapping secrets file warns and has no keys; an esphome tag uses esphome's loader."""
    (tmp_path / "secrets.yaml").write_text(secrets_text, encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        sources = read_dependency_sources(
            ("secrets.yaml",), "p: !secret wifi_password\n", LoadBatch(tmp_path)
        )

    assert bool(dict(sources.lines)["secrets.yaml"]) is digests
    assert any("is not a mapping" in r.getMessage() for r in caplog.records) is not digests


def test_load_device_yaml_tracked_keeps_a_parent_directory_include_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a relative config dir, an include outside it is tracked by its absolute path."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "shared").mkdir()
    (tmp_path / "shared" / "filters.yaml").write_text("- multiply: 2\n", encoding="utf-8")
    (tmp_path / "configs").mkdir()
    yaml_file = Path("configs") / "kitchen.yaml"
    yaml_file.write_text(
        "sensor:\n  - platform: template\n    name: x\n"
        "    filters: !include ../shared/filters.yaml\n",
        encoding="utf-8",
    )

    _config, dependencies, _complete = _load_tracked(yaml_file)
    sources = read_dependency_sources(
        dependencies, yaml_file.read_text(encoding="utf-8"), LoadBatch(Path("configs"))
    )

    shared = os.path.normcase(os.path.abspath("shared/filters.yaml"))  # noqa: PTH100
    assert dependencies == (shared,)
    assert dict(sources.lines) == {shared: _digest_lines(["- multiply: 2"])}


def test_unreadable_dependency_withholds_the_digest_and_warns_once_per_batch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An unreadable dependency keeps its stat key but yields no digest; the batch warns once."""
    yaml_file = _write_include_fleet(tmp_path)
    content = yaml_file.read_text(encoding="utf-8")
    filters = tmp_path / "packages" / "filters.yaml"
    filters.unlink()
    filters.mkdir()
    batch = LoadBatch(tmp_path)

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            with pytest.raises(UnreadableDependencyError, match=r"packages/filters\.yaml"):
                read_dependency_sources(_FLEET_DEPENDENCIES, content, batch)

    assert (
        sum("Could not read packages/filters.yaml" in r.getMessage() for r in caplog.records) == 1
    )
    assert batch.stat_key("packages/filters.yaml") == safe_stat_key(filters)
    device = load_device_from_storage(yaml_file, shallow=True, dependencies=_FLEET_DEPENDENCIES)
    assert device.dependencies == _FLEET_DEPENDENCIES
    assert device.content_fingerprint == ""


def test_read_dependency_sources_memo_reads_each_file_once(tmp_path: Path) -> None:
    """A batch memo serves a second device's read of the same file without touching disk."""
    content = _write_include_fleet(tmp_path).read_text(encoding="utf-8")
    batch = LoadBatch(tmp_path)

    with mock.patch(
        "esphome_device_builder.helpers.device_yaml._dependencies.read_text_with_stat",
        wraps=read_text_with_stat,
    ) as read:
        first = read_dependency_sources(_FLEET_DEPENDENCIES, content, batch)
        second = read_dependency_sources(_FLEET_DEPENDENCIES, content, batch)

    assert read.call_count == len(_FLEET_DEPENDENCIES)
    assert second == first


def test_read_dependency_sources_serves_an_unchanged_secrets_file_from_the_cache(
    tmp_path: Path,
) -> None:
    """A later batch stats an unchanged secrets file instead of reading it; an edit re-reads."""
    content = _write_include_fleet(tmp_path).read_text(encoding="utf-8")
    secrets = tmp_path / "secrets.yaml"
    first = read_dependency_sources(_FLEET_DEPENDENCIES, content, LoadBatch(tmp_path))

    with mock.patch(
        "esphome_device_builder.helpers.device_yaml._dependencies.read_text_with_stat",
        wraps=read_text_with_stat,
    ) as read:
        cached = read_dependency_sources(_FLEET_DEPENDENCIES, content, LoadBatch(tmp_path))
        secrets.write_text("api_key: abcdef\nunrelated: zzz\n", encoding="utf-8")
        edited = read_dependency_sources(_FLEET_DEPENDENCIES, content, LoadBatch(tmp_path))

    assert cached == first
    assert [c.args[0] for c in read.call_args_list].count(secrets) == 1
    assert dict(edited.lines)["secrets.yaml"] == _digest_lines(['api_key: "abcdef"'])


def test_load_device_from_storage_digest_agrees_between_shallow_and_deep(
    tmp_path: Path,
) -> None:
    """A shallow load fed the persisted list digests exactly what the deep load discovers."""
    yaml_file = _write_include_fleet(tmp_path)

    deep = load_device_from_storage(yaml_file)
    shallow = load_device_from_storage(yaml_file, shallow=True, dependencies=deep.dependencies)
    unknown = load_device_from_storage(yaml_file, shallow=True)

    assert deep.dependencies == _FLEET_DEPENDENCIES
    assert deep.content_fingerprint.startswith(CONTENT_FINGERPRINT_VERSION)
    assert shallow.content_fingerprint == deep.content_fingerprint
    assert unknown.dependencies is None
    assert unknown.content_fingerprint == ""


def test_load_device_from_storage_keeps_known_dependencies_when_parse_fails(
    tmp_path: Path,
) -> None:
    """A mid-edit syntax error keeps the last known list watched and withholds the digest."""
    _write_include_fleet(tmp_path)
    yaml_file = tmp_path / "kitchen.yaml"
    yaml_file.write_text("esphome: [\n", encoding="utf-8")

    device = load_device_from_storage(yaml_file, dependencies=("packages/common.yaml",))

    assert device.dependencies == ("packages/common.yaml",)
    assert device.content_fingerprint == ""


def test_digest_moves_only_on_content_in_play(tmp_path: Path) -> None:
    """Comments and unrelated secrets leave it alone; package and used-secret edits move it."""
    yaml_file = _write_include_fleet(tmp_path)
    filters = tmp_path / "packages" / "filters.yaml"
    secrets = tmp_path / "secrets.yaml"
    baseline = load_device_from_storage(yaml_file).content_fingerprint

    filters.write_text("# a note\n- multiply: 2\n", encoding="utf-8")
    assert load_device_from_storage(yaml_file).content_fingerprint == baseline

    secrets.write_text("api_key: abc\nunrelated: yyy\n", encoding="utf-8")
    bump_mtime(secrets)
    assert load_device_from_storage(yaml_file).content_fingerprint == baseline

    secrets.write_text("api_key: abz\nunrelated: yyy\n", encoding="utf-8")
    bump_mtime(secrets)
    rotated = load_device_from_storage(yaml_file).content_fingerprint
    assert rotated != baseline

    filters.write_text("- multiply: 3\n", encoding="utf-8")
    assert load_device_from_storage(yaml_file).content_fingerprint not in (baseline, rotated)


def test_load_device_from_storage_pending_changes_sees_a_newer_package(tmp_path: Path) -> None:
    """Without hashes, a package edited after the last compile counts as pending."""
    yaml_file = _write_include_fleet(tmp_path)
    build_path = tmp_path / ".esphome" / "build" / "kitchen"
    firmware = build_path / ".pioenvs" / "firmware.bin"
    firmware.parent.mkdir(parents=True)
    firmware.write_bytes(b"")
    write_storage_json(tmp_path, "kitchen.yaml", firmware_bin_path=firmware, build_path=build_path)
    package = tmp_path / "packages" / "common.yaml"
    os.utime(yaml_file, (1000, 1000))
    os.utime(firmware, (2000, 2000))
    os.utime(tmp_path / "packages" / "filters.yaml", (1500, 1500))

    os.utime(package, (1500, 1500))
    assert load_device_from_storage(yaml_file).has_pending_changes is False

    os.utime(package, (3000, 3000))
    assert load_device_from_storage(yaml_file).has_pending_changes is True


def test_load_device_yaml_drops_removed_keys(tmp_path: Path) -> None:
    """A ``!remove`` over a package key leaves no key behind, at the top level or nested."""
    (tmp_path / "k.yaml").write_text(
        "packages:\n  v:\n    api:\n      encryption:\n        key: x\n    mqtt:\n"
        "      broker: b\n\napi:\n  encryption: !remove\nmqtt: !remove\n",
        encoding="utf-8",
    )
    config = device_yaml.load_device_yaml(tmp_path / "k.yaml")
    assert config is not None
    assert "mqtt" not in config
    assert config["api"] == {}


def test_wifi_block_lines_omit_fallback_ap_on_platform_without_captive_portal() -> None:
    """A platform outside the captive-portal set gets only a blank separator after wifi."""
    lines = device_yaml._generation._wifi_block_lines("net", "pw", "ap", "esp32h2")
    assert lines[-1] == ""
    assert "  ap:" not in lines

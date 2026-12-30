"""Tests for the pure ``helpers/yaml.py`` functions.

The helper module is purely string transforms — no file I/O, no
event-loop concerns — but it's easy to break in subtle ways
because the YAML it edits is unparsed text. The functions covered
here back the clone, friendly-name editor, and add-component
paths.

What we pin:

* ``rewrite_name_or_substitution`` — clone's hostname rewrite,
  with substitution-aware redirect when ``name: ${var}`` shows up.
* ``upsert_yaml_leaf_under_top_block`` — friendly_name editor's
  rewrite-or-insert path. Three shapes (rewrite existing leaf /
  insert into existing block / prepend a new block) plus the
  YAML-directive anchoring for configs starting with ``%YAML`` /
  ``---``.
* ``merge_component_yaml`` — adding a second sensor / output /
  switch must splice into the existing platform block instead of
  emitting a duplicate top-level key. A non-platform component
  (one without an ``<entity>:`` domain) falls through to plain
  append. The splice algorithm preserves trailing blank lines and
  any blocks that follow.
"""

from __future__ import annotations

import random
import string
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from esphome.core import EsphomeError

from esphome_device_builder.helpers.api import CommandError
from esphome_device_builder.helpers.yaml import (
    YamlUpsertNotSupportedError,
    _mapping_body_to_list_item,
    _normalize_multi_conf_block,
    _safe_yaml_scalar,
    _splice_into_domain_block,
    _splice_into_multi_conf_block,
    _split_value_and_comment,
    _strip_yaml_quotes,
    child_block_end,
    fallback_ap_ssid,
    generate_api_encryption_key,
    generate_component_yaml,
    is_plain_literal_scalar,
    is_retargetable_name,
    load_yaml_fast_then_esphome,
    merge_component_yaml,
    parse_substitution_ref,
    read_yaml_scalar,
    rewrite_api_encryption_key,
    rewrite_fallback_ap_ssid,
    rewrite_name_or_substitution,
    rewrite_rename_content,
    rewrite_yaml_scalar,
    upsert_api_encryption_key,
    upsert_yaml_leaf_under_top_block,
    write_user_yaml,
)
from esphome_device_builder.helpers.yaml import component as yaml_component
from esphome_device_builder.helpers.yaml.component import (
    _first_defined_id,
    _format_flow_yaml_value,
    _line_defined_id,
    _list_item_indent,
)
from esphome_device_builder.helpers.yaml.scalar import (
    ESPHOME_YAML_INDENT,
    _plain_is_fast_safe,
    _plain_is_safe,
)
from esphome_device_builder.helpers.yaml.scan import (
    block_end_index,
    find_block_header,
    top_level_key_index,
)
from esphome_device_builder.helpers.yaml.writing_layout import _locate_singleton_block
from esphome_device_builder.models import ErrorCode
from esphome_device_builder.models.common import ConfigEntry, ConfigEntryType
from esphome_device_builder.models.components import (
    ComponentCatalogEntry,
    ComponentCategory,
)


def _component(
    *,
    component_id: str,
    category: str,
    name: str = "test",
    multi_conf: bool = False,
) -> ComponentCatalogEntry:
    """Minimal ComponentCatalogEntry — fields needed by yaml helpers only.

    The model carries a lot of catalog metadata (description,
    docs_url, config_entries, etc.) that the yaml helpers don't
    touch. Stub them with empty defaults so the test reads without
    boilerplate.
    """
    return ComponentCatalogEntry(
        id=component_id,
        name=name,
        description="",
        category=category,
        multi_conf=multi_conf,
    )


# ---------------------------------------------------------------------------
# parse_substitution_ref / rewrite_name_or_substitution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("$devicename", "devicename"),
        ("${devicename}", "devicename"),
        ('"$devicename"', "devicename"),
        ("'${devicename}'", "devicename"),
        ("  ${devicename}  ", "devicename"),
        ("kitchen", None),
        ("$1bad", None),  # name must start with letter / underscore
        ("my-${suffix}", None),  # mixed value, not a pure ref
        ("${a}${b}", None),  # multiple refs
        ("", None),
    ],
)
def test_parse_substitution_ref(value: str, expected: str | None) -> None:
    """Pin the variable-name parser's accept / reject contract.

    Pure references (``$var`` / ``${var}`` optionally quoted)
    return the variable name; anything with extra glue or a
    malformed identifier returns ``None`` so the caller falls
    back to a literal rewrite rather than wreck a partial match.
    """
    assert parse_substitution_ref(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("kitchen", True),
        ('"kitchen"', True),
        ("'kitchen-1'", True),
        ("", False),
        ("   ", False),
        ("${devicename}", False),
        ("$devicename", False),
        ("kitchen_${suffix}", False),  # embedded substitution
        ("${loc}-sensor", False),
        ("!include name.yaml", False),
        ("!secret node_name", False),
    ],
)
def test_is_plain_literal_scalar(value: str, expected: bool) -> None:
    """Plain literals pass; empty, tagged, or substitution-bearing values don't."""
    assert is_plain_literal_scalar(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("kitchen", True),
        ("${devicename}", True),  # pure ref -> rewrite the substitution def
        ("$devicename", True),
        ('"${devicename}"', True),
        ("kitchen_${suffix}", False),  # embedded -> would flatten
        ("${loc}-sensor", False),
        ("!include name.yaml", False),
        ("", False),
    ],
)
def test_is_retargetable_name(value: str, expected: bool) -> None:
    """Plain literals and pure ${var} refs are retargetable; embedded/tag aren't."""
    assert is_retargetable_name(value) is expected


def test_rewrite_name_or_substitution_redirects_through_substitution() -> None:
    """The wizard / dashboard_import shape: name lives in substitutions.

    ``esphome.name: ${devicename}`` paired with
    ``substitutions.devicename: kitchen`` is the canonical pattern
    ESPHome's wizard emits. Rewriting the leaf with a literal
    would orphan the substitution and break any other consumer
    (a sensor named ``${devicename}_temp``, etc.). Pin that the
    rewrite walks to the substitution definition instead.
    """
    yaml = (
        "substitutions:\n"
        "  devicename: acfloatmonitor32\n"
        "  friendly_name: AC Float Monitor 32\n"
        "esphome:\n"
        "  name: ${devicename}\n"
        "  friendly_name: ${friendly_name}\n"
    )
    out = rewrite_name_or_substitution(yaml, ("esphome", "name"), "bedroom-bulb")
    # Substitution definition flipped, leaf still references the var.
    assert "  devicename: bedroom-bulb\n" in out
    assert "  name: ${devicename}\n" in out
    # Other substitutions untouched.
    assert "  friendly_name: AC Float Monitor 32\n" in out


def test_rewrite_name_or_substitution_falls_through_to_literal() -> None:
    """A literal value gets rewritten on the leaf line directly."""
    yaml = "esphome:\n  name: kitchen\n"
    out = rewrite_name_or_substitution(yaml, ("esphome", "name"), "bedroom-bulb")
    assert out == "esphome:\n  name: bedroom-bulb\n"


def test_rewrite_name_or_substitution_handles_dollar_form() -> None:
    """Both ``$var`` and ``${var}`` reference shapes redirect."""
    yaml = "substitutions:\n  devicename: kitchen\nesphome:\n  name: $devicename\n"
    out = rewrite_name_or_substitution(yaml, ("esphome", "name"), "bedroom-bulb")
    assert "  devicename: bedroom-bulb\n" in out
    assert "  name: $devicename\n" in out


def test_rewrite_name_or_substitution_falls_through_when_substitution_not_local() -> None:
    """A leaf that references an unresolved variable rewrites the leaf.

    The substitutions block is in a package / ``!include``d file
    we can't see — better to land the literal on the leaf than
    silently no-op. The user can then edit the package definition
    if they want substitution-driven cloning.
    """
    yaml = "esphome:\n  name: ${devicename}\n"
    out = rewrite_name_or_substitution(yaml, ("esphome", "name"), "bedroom-bulb")
    assert "  name: bedroom-bulb\n" in out


def test_rewrite_name_or_substitution_handles_mixed_value_via_leaf() -> None:
    """Partial reference (``${prefix}-suffix``) rewrites the leaf, not the prefix.

    Splitting ``${prefix}-suffix`` into a substitution rewrite +
    suffix preservation isn't possible without changing what
    ``${prefix}`` resolves to elsewhere. Land the new value as a
    literal on the leaf and let the user clean up.
    """
    yaml = "substitutions:\n  prefix: my\nesphome:\n  name: ${prefix}-suffix\n"
    out = rewrite_name_or_substitution(yaml, ("esphome", "name"), "bedroom-bulb")
    assert "  prefix: my\n" in out  # untouched
    assert "  name: bedroom-bulb\n" in out  # leaf flipped to literal


# ---------------------------------------------------------------------------
# rewrite_rename_content
# ---------------------------------------------------------------------------


def test_rewrite_rename_content_rewrites_literal() -> None:
    yaml = "esphome:\n  name: kitchen\n"
    out = rewrite_rename_content(yaml, "bedroom-bulb", remedy="Fix it.")
    assert out == "esphome:\n  name: bedroom-bulb\n"


def test_rewrite_rename_content_redirects_through_local_substitution() -> None:
    yaml = "substitutions:\n  devicename: kitchen\nesphome:\n  name: ${devicename}\n"
    out = rewrite_rename_content(yaml, "bedroom-bulb", remedy="Fix it.")
    assert "  devicename: bedroom-bulb\n" in out
    assert "  name: ${devicename}\n" in out


@pytest.mark.parametrize(
    "yaml",
    [
        pytest.param("wifi:\n  ssid: x\n", id="missing_name"),
        pytest.param("esphome:\n  name: kitchen_${suffix}\n", id="embedded_substitution"),
        pytest.param("esphome:\n  name: ${devicename}\n", id="nonlocal_substitution"),
        pytest.param("esphome:\n  name: !include name.yaml\n", id="tagged_value"),
    ],
)
def test_rewrite_rename_content_refuses_non_retargetable(yaml: str) -> None:
    """Shapes that would flatten indirection (or have no name) refuse with the remedy."""
    with pytest.raises(CommandError) as excinfo:
        rewrite_rename_content(yaml, "bedroom-bulb", remedy="Do the thing.")
    assert excinfo.value.code == ErrorCode.INVALID_ARGS
    assert excinfo.value.message.endswith("Do the thing.")


# ---------------------------------------------------------------------------
# fallback_ap_ssid
# ---------------------------------------------------------------------------


def test_fallback_ap_ssid_truncates_by_utf8_bytes_not_characters() -> None:
    """Non-ASCII friendly names must fit ESPHome's 32-byte ssid cap (issue #3144)."""
    label = "Kotłownia Światło"
    ssid = fallback_ap_ssid(label)
    assert ssid.endswith(" Fallback Hotspot")
    assert len(ssid.encode("utf-8")) <= 32
    assert ssid == "Kotłownia Świ Fallback Hotspot"


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        pytest.param("Kitchen", "Kitchen Fallback Hotspot", id="short_ascii"),
        pytest.param("Living Room Lamp", "Living Room Lam Fallback Hotspot", id="long_ascii"),
    ],
)
def test_fallback_ap_ssid_ascii_unchanged(label: str, expected: str) -> None:
    ssid = fallback_ap_ssid(label)
    assert ssid == expected
    assert len(ssid.encode("utf-8")) <= 32


# ---------------------------------------------------------------------------
# rewrite_fallback_ap_ssid
# ---------------------------------------------------------------------------

_AP_YAML = """\
esphome:
  name: kitchen
  friendly_name: Kitchen Lamp

wifi:
  ssid: !secret wifi_ssid
  password: !secret wifi_password

  ap:
    ssid: Kitchen Lamp Fallback Hotspot
    password: "abc123def456"

captive_portal:
"""


def test_rewrite_fallback_ap_ssid_retargets_generated_value() -> None:
    out = rewrite_fallback_ap_ssid(_AP_YAML, "Kitchen Lamp", "Bedroom Bulb")
    assert "    ssid: Bedroom Bulb Fallback Hotspot\n" in out
    assert "Kitchen Lamp Fallback Hotspot" not in out
    # Siblings untouched.
    assert '    password: "abc123def456"\n' in out
    assert "  ssid: !secret wifi_ssid\n" in out


def test_rewrite_fallback_ap_ssid_matches_quoted_value_and_requotes() -> None:
    yaml_text = _AP_YAML.replace(
        "ssid: Kitchen Lamp Fallback Hotspot", 'ssid: "Kitchen #2 Fallback Hotspot"'
    )
    out = rewrite_fallback_ap_ssid(yaml_text, "Kitchen #2", "Bedroom #3")
    assert '    ssid: "Bedroom #3 Fallback Hotspot"\n' in out


def test_rewrite_fallback_ap_ssid_matches_truncated_long_label() -> None:
    """A label trimmed to the 32-byte cap at generation time still matches."""
    label = "Very Long Device Name That Overflows"
    generated = fallback_ap_ssid(label)
    assert label not in generated
    yaml_text = _AP_YAML.replace("Kitchen Lamp Fallback Hotspot", generated)
    out = rewrite_fallback_ap_ssid(yaml_text, label, "Short")
    assert "    ssid: Short Fallback Hotspot\n" in out


@pytest.mark.parametrize(
    "current",
    [
        pytest.param("ssid: Kitchen Custom AP", id="customized"),
        pytest.param("ssid: !secret ap_ssid", id="secret_tag"),
        pytest.param("ssid: ${ap_ssid}", id="substitution"),
        pytest.param("ssid: Kitchen Lamp ${suffix}", id="embedded_substitution"),
    ],
)
def test_rewrite_fallback_ap_ssid_leaves_non_generated_values(current: str) -> None:
    yaml_text = _AP_YAML.replace("ssid: Kitchen Lamp Fallback Hotspot", current)
    assert rewrite_fallback_ap_ssid(yaml_text, "Kitchen Lamp", "Bedroom") == yaml_text


def test_rewrite_fallback_ap_ssid_noop_without_ap_leaf() -> None:
    yaml_text = "esphome:\n  name: kitchen\n\nwifi:\n  ssid: !secret wifi_ssid\n"
    assert rewrite_fallback_ap_ssid(yaml_text, "kitchen", "bedroom") == yaml_text


def test_rewrite_fallback_ap_ssid_noop_when_labels_missing_or_equal() -> None:
    assert rewrite_fallback_ap_ssid(_AP_YAML, None, "Bedroom") == _AP_YAML
    assert rewrite_fallback_ap_ssid(_AP_YAML, "Kitchen Lamp", None) == _AP_YAML
    assert rewrite_fallback_ap_ssid(_AP_YAML, "Kitchen Lamp", "Kitchen Lamp") == _AP_YAML


# ---------------------------------------------------------------------------
# upsert_yaml_leaf_under_top_block
# ---------------------------------------------------------------------------


def test_upsert_yaml_leaf_rewrites_existing_leaf_via_substitution_helper() -> None:
    """Existing leaf path → rewrite (substitution-aware).

    Pin that the rewrite path delegates to
    ``rewrite_name_or_substitution`` so the substitution-redirect
    behaviour is preserved when the leaf already exists.
    """
    yaml = "substitutions:\n  friendly_name: Old\nesphome:\n  friendly_name: ${friendly_name}\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "New")
    # Substitution definition flipped, leaf still references the var.
    assert "  friendly_name: New\n" in out
    assert "  friendly_name: ${friendly_name}\n" in out


def test_upsert_yaml_leaf_inserts_into_existing_block() -> None:
    """``esphome:`` exists, no ``friendly_name:`` — insert into the block.

    The new line lands at the end of the block (after any other
    children) so the existing layout — comments above, sibling
    keys in their original order — survives untouched.
    """
    yaml = "esphome:\n  name: kitchen\n  area: Kitchen\nesp32:\n  variant: ESP32\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Reading Lamp")
    assert out == (
        "esphome:\n"
        "  name: kitchen\n"
        "  area: Kitchen\n"
        "  friendly_name: Reading Lamp\n"
        "esp32:\n  variant: ESP32\n"
    )


def test_upsert_yaml_leaf_matches_existing_child_indent() -> None:
    """4-space children get a 4-space-indented insert, not a hardcoded 2.

    Hand-edited configs that use 4-space indent shouldn't suddenly
    sprout a 2-space-indented sibling. Detect the indent from any
    existing child and match it.
    """
    yaml = "esphome:\n    name: kitchen\nesp32:\n    variant: ESP32\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Reading Lamp")
    assert "    friendly_name: Reading Lamp\n" in out


def test_upsert_yaml_leaf_preserves_tab_indent() -> None:
    """
    Tab-indented children get a tab-indented insert, not column 0.

    PyYAML (and ESPHome's own loader) accept tab-indented YAML, so
    we need to round-trip it; a spaces-only indent-capture step
    collapsed the prefix to ``""`` and emitted the new leaf at
    column 0, producing a sibling top-level key outside the block.
    """
    before = "esphome:\n\tname: kitchen\n"
    after = upsert_yaml_leaf_under_top_block(before, "esphome", "friendly_name", "Kitchen")
    assert after == "esphome:\n\tname: kitchen\n\tfriendly_name: Kitchen\n"


def test_upsert_yaml_leaf_handles_missing_final_newline() -> None:
    """An end-of-file insert must not splice onto a bare last line."""
    out = upsert_yaml_leaf_under_top_block("esphome:\n  name: x", "esphome", "friendly_name", "V")
    assert out == "esphome:\n  name: x\n  friendly_name: V\n"


def test_upsert_yaml_leaf_preserves_crlf_line_endings() -> None:
    """Inserted lines match a CRLF file's endings."""
    out = upsert_yaml_leaf_under_top_block(
        "esphome:\r\n  name: x\r\n", "esphome", "friendly_name", "V"
    )
    assert out == "esphome:\r\n  name: x\r\n  friendly_name: V\r\n"


def test_upsert_yaml_leaf_prepends_new_block_when_missing() -> None:
    """No ``esphome:`` block at all — prepend a fresh one with the leaf.

    Package-driven config where ``esphome:`` lives in an
    ``!include``d file. The local override-by-merge means
    inserting our own ``esphome: { friendly_name: ... }`` here
    actually wins on the device.
    """
    yaml = "packages:\n  base: !include common/base.yaml\nesp32:\n  variant: ESP32\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Reading Lamp")
    # New block at the top.
    assert out.startswith("esphome:\n  friendly_name: Reading Lamp\n")
    # Pre-existing top-level keys preserved verbatim.
    assert "packages:\n  base: !include common/base.yaml\n" in out
    assert "esp32:\n  variant: ESP32\n" in out


def test_upsert_yaml_leaf_anchors_below_yaml_directives_and_doc_marker() -> None:
    """``%YAML 1.2`` + ``---`` stay at byte 0; new block lands below."""
    yaml = "%YAML 1.2\n---\n\npackages:\n  base: !include common/base.yaml\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Reading Lamp")
    assert out.startswith("%YAML 1.2\n---\n")
    assert "---\n\nesphome:\n  friendly_name: Reading Lamp\n" in out
    assert "packages:\n  base: !include common/base.yaml\n" in out


def test_upsert_yaml_leaf_anchors_below_doc_marker_only() -> None:
    """Bare ``---`` at the top stays at byte 0."""
    yaml = "---\nesp32:\n  variant: ESP32\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Reading Lamp")
    assert out.startswith("---\nesphome:\n  friendly_name: Reading Lamp\n")


def test_upsert_yaml_leaf_anchors_when_file_is_only_marker() -> None:
    """File containing only ``---`` + blank still anchors past the marker."""
    out = upsert_yaml_leaf_under_top_block("---\n\n", "esphome", "friendly_name", "X")
    assert out == "---\n\nesphome:\n  friendly_name: X\n"


def test_upsert_yaml_leaf_skips_indented_comments_inside_block() -> None:
    """Indented ``#`` inside the block doesn't end it or steal its indent."""
    yaml = "esphome:\n  name: x\n  # mid-block note\n  area: Y\nesp32:\n  variant: ESP32\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Lamp")
    assert "  # mid-block note\n" in out
    assert "  friendly_name: Lamp\n" in out


def test_upsert_yaml_leaf_inserts_before_trailing_blank_lines() -> None:
    """Blank lines between block end and next block aren't part of the block."""
    yaml = "esphome:\n  name: x\n\n\nesp32:\n  variant: ESP32\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Lamp")
    # New leaf lands right after ``name:``, before the blank gap.
    assert "  name: x\n  friendly_name: Lamp\n\n\nesp32:" in out


def test_upsert_yaml_leaf_safely_quotes_yaml_specials_on_insert() -> None:
    """``Bedroom #2`` round-trips through ``_safe_yaml_scalar`` quoting on insert.

    The insert path renders the value through the same safe-quote
    helper the rewrite path uses, so a value with `` #`` /
    ``: `` / leading indicator chars / reserved bool/null spelling
    can't quietly truncate or split into a key/value pair.
    """
    yaml = "esphome:\n  name: kitchen\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Bedroom #2")
    assert '  friendly_name: "Bedroom #2"\n' in out


def test_upsert_yaml_leaf_block_with_no_children_uses_default_indent() -> None:
    r"""Block with no children to copy from defaults to two spaces.

    Edge case: a ``esphome:\n`` line with no body (already
    declared but empty). Insert with the ESPHome-canonical
    two-space indent.
    """
    yaml = "esphome:\nesp32:\n  variant: ESP32\n"
    out = upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Reading Lamp")
    assert out.startswith("esphome:\n  friendly_name: Reading Lamp\n")


def test_upsert_yaml_leaf_rejects_flow_style_mapping() -> None:
    """``esphome: { … }`` flow-style raises ``YamlUpsertNotSupportedError``.

    The line-based walker can't safely insert into a single-line
    flow scalar without re-parsing the whole mapping. Rather than
    silently prepending a duplicate ``esphome:`` key (which would
    produce an invalid config that ESPHome rejects with a
    confusing duplicate-key error), reject up-front so callers
    can surface a real "switch to block style" message.
    """
    yaml = "esphome: { name: kitchen }\nesp32:\n  variant: ESP32\n"
    with pytest.raises(YamlUpsertNotSupportedError, match=r"flow-style|block style"):
        upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Lamp")


def test_upsert_yaml_leaf_rejects_tagged_value_at_block_header() -> None:
    """``esphome: !include packaged.yaml`` also raises.

    The block header has a tagged value rather than a nested
    block — the walker has nothing to walk into, and prepending
    a sibling ``esphome:`` would duplicate the key.
    """
    yaml = "esphome: !include packaged.yaml\nesp32:\n  variant: ESP32\n"
    with pytest.raises(YamlUpsertNotSupportedError):
        upsert_yaml_leaf_under_top_block(yaml, "esphome", "friendly_name", "Lamp")


# ---------------------------------------------------------------------------
# read_yaml_scalar
# ---------------------------------------------------------------------------


def test_read_yaml_scalar_returns_raw_value_with_quotes_intact() -> None:
    """``read_yaml_scalar`` returns what the rewrite transform would see."""
    yaml = 'esphome:\n  name: "kitchen"  # primary\n'
    assert read_yaml_scalar(yaml, ("esphome", "name")) == '"kitchen"'


def test_read_yaml_scalar_returns_none_when_path_missing() -> None:
    """Missing path → ``None``."""
    yaml = "esphome:\n  name: kitchen\n"
    assert read_yaml_scalar(yaml, ("api", "encryption", "key")) is None


def test_read_yaml_scalar_returns_empty_string_for_empty_value() -> None:
    """Empty scalar → ``""`` (distinguishable from missing path's ``None``)."""
    yaml = "esphome:\n  name: \n"
    assert read_yaml_scalar(yaml, ("esphome", "name")) == ""


def test_read_yaml_scalar_returns_empty_for_comment_only_leaf() -> None:
    """``name: # placeholder`` reads as empty, not as ``"# placeholder"``."""
    yaml = "esphome:\n  name: # placeholder\n"
    assert read_yaml_scalar(yaml, ("esphome", "name")) == ""


# ---------------------------------------------------------------------------
# rewrite_yaml_scalar (the generic walker)
# ---------------------------------------------------------------------------


def test_rewrite_yaml_scalar_rejects_off_path_nested_match() -> None:
    """A leaf at the right depth but wrong ancestor chain doesn't match.

    Pin the soundness fix for an earlier bug: tracking only on-path
    ancestors meant a YAML like ``api: {something: {encryption:
    {key: ...}}}`` would falsely satisfy the path
    ``("api", "encryption", "key")`` because ``something`` was
    invisible to the ancestor check. The walker now pushes every
    mapping key — on-path or not — so off-path branches show up in
    the ancestor chain and the comparison fails correctly.
    """
    yaml = (
        "api:\n"
        "  something:\n"
        "    encryption:\n"
        '      key: "off-path-value"\n'
        "  encryption:\n"
        '    key: "real-value"\n'
    )
    out = rewrite_yaml_scalar(yaml, ("api", "encryption", "key"), lambda _raw: '"new-key"')
    # Off-path leaf untouched.
    assert '      key: "off-path-value"' in out
    # On-path leaf rewritten.
    assert '    key: "new-key"' in out
    assert "real-value" not in out


def test_rewrite_yaml_scalar_walks_arbitrary_path() -> None:
    """The walker locates a leaf at any nested path the caller supplies.

    Pin that the abstraction isn't hardcoded to the three known
    callers — a future caller (``logger:`` log levels,
    ``substitutions:`` keys, etc.) gets the same machinery for free.
    """
    yaml = "logger:\n  level: INFO\n  logs:\n    api: WARN\n    wifi: VERBOSE\n"
    out = rewrite_yaml_scalar(yaml, ("logger", "logs", "api"), lambda _: "DEBUG")
    assert "    api: DEBUG\n" in out
    # Sibling untouched.
    assert "    wifi: VERBOSE\n" in out


def test_rewrite_yaml_scalar_transform_returning_none_is_a_noop() -> None:
    """A transform that returns ``None`` leaves the file unchanged.

    Callers signal "matched but don't rewrite" (e.g. the encryption
    key path skips ``!secret`` indirections) by returning ``None``;
    the helper must round-trip the input verbatim then.
    """
    yaml = "esphome:\n  name: kitchen\n"
    assert rewrite_yaml_scalar(yaml, ("esphome", "name"), lambda _: None) == yaml


def test_rewrite_yaml_scalar_ignores_lookalike_at_wrong_path() -> None:
    """A leaf key that matches name but lives elsewhere stays put.

    ``name:`` under ``wifi:`` shares the leaf key with
    ``esphome.name`` — the path-aware walker must reject the wrong
    parent chain.
    """
    yaml = "esphome:\n  name: kitchen\nwifi:\n  name: home_network\n"
    out = rewrite_yaml_scalar(yaml, ("esphome", "name"), lambda _: "kitchen-2")
    assert "  name: kitchen-2\n" in out
    assert "  name: home_network\n" in out  # untouched


def test_rewrite_yaml_scalar_only_rewrites_first_match() -> None:
    """Pathological YAMLs with two sibling keys: only the first is touched.

    Well-formed configs declare each path once, but the helper's
    behaviour on duplicates is documented as "first match wins" so
    callers don't have to defend against it.
    """
    yaml = "esphome:\n  name: first\n  name: second\n"
    out = rewrite_yaml_scalar(yaml, ("esphome", "name"), lambda _: "renamed")
    assert "  name: renamed\n" in out
    # Second occurrence stays put (and would still be rejected by
    # ESPHome at compile time — the helper doesn't fix duplicate
    # keys, just doesn't make them worse).
    assert "  name: second\n" in out


def test_rewrite_yaml_scalar_preserves_comment_only_leaf() -> None:
    """A value-less leaf with a trailing comment keeps the comment after rewrite."""
    before = "esphome:\n  name: # placeholder\n"
    after = rewrite_yaml_scalar(before, ("esphome", "name"), lambda _raw: "kitchen")
    assert after == "esphome:\n  name: kitchen # placeholder\n"


def test_rewrite_yaml_scalar_empty_path_is_a_noop() -> None:
    """An empty path is meaningless; helper returns the input unchanged."""
    yaml = "esphome:\n  name: kitchen\n"
    assert rewrite_yaml_scalar(yaml, (), lambda _: "x") == yaml


def test_rewrite_yaml_scalar_skips_list_items() -> None:
    """A ``- key: value`` line under a mapping doesn't satisfy the path.

    The walker only matches plain mapping nesting — the path
    ``("sensor", "name")`` shouldn't accidentally rewrite a sensor
    list-item's ``name:``. (List support would land as a separate
    feature with explicit semantics.)
    """
    yaml = "sensor:\n  - platform: dht\n    name: first\n"
    out = rewrite_yaml_scalar(yaml, ("sensor", "name"), lambda _: "x")
    assert out == yaml


def test_rewrite_yaml_scalar_pops_deeper_frames_at_next_list_item() -> None:
    """A list-item line at indent N pops every frame at indent ≥ N.

    Pin the inner-pop branch in the list-item handling: when the
    walker encounters a second list item at the same indent as the
    first, the first item's contents (which got pushed onto the
    stack as ``(indent, key)`` frames) must be popped so the new
    item starts with a clean ancestor chain. Without this, a leaf
    inside the second item would inherit the previous item's
    keys in its ancestor check.
    """
    # Two ``sensor:`` list items. After processing item 1's
    # ``name: first``, the stack has ``[(0,"sensor"), (2,"-list-"),
    # (4,"name")]``. The next item's ``- platform: bme280`` at
    # indent 2 must pop both ``name`` and the previous list frame
    # before pushing a fresh list frame.
    yaml = "sensor:\n  - platform: dht\n    name: first\n  - platform: bme280\n    name: second\n"
    captured: list[str] = []

    def _capture(raw: str) -> str | None:
        captured.append(raw)
        return None

    # Path that doesn't match anything walks the whole document
    # without an early return — exercises the full pop-then-push
    # sequence at every list item without short-circuiting on the
    # first match.
    rewrite_yaml_scalar(yaml, ("never", "matches"), _capture)
    assert captured == []  # no leaf at the off-path target


def test_rewrite_yaml_scalar_skips_block_scalar_continuation_lines() -> None:
    """Lines inside a ``|`` block scalar don't match the mapping-key regex.

    Pin the ``not m: continue`` branch: a block scalar's
    continuation lines (like ``multi-line content`` here) don't
    satisfy ``_MAPPING_KEY_LINE``'s anchor and aren't list items
    either, so the walker just skips them without touching the
    stack. The leaf at the right path further down should still
    match correctly.
    """
    yaml = (
        "esphome:\n"
        "  name: kitchen\n"
        "  comment: |\n"
        "    multi-line description\n"
        "    spanning two lines\n"
        "wifi:\n"
        "  ssid: home\n"
    )
    out = rewrite_yaml_scalar(yaml, ("wifi", "ssid"), lambda _: "renamed")
    assert "  ssid: renamed\n" in out
    # Block scalar contents are pure text — must not be modified.
    assert "    multi-line description\n" in out
    assert "    spanning two lines\n" in out


def test_rewrite_yaml_scalar_honours_hash_inside_quoted_value() -> None:
    r"""A ``#`` inside a quoted scalar is part of the value, not a comment.

    Earlier draft used ``re.compile(r"^(.*?)(\s+#.*)?$")`` which
    splits at the first ``\s+#`` regardless of quote state.
    Reading ``friendly_name: "Bedroom #2"`` would then yield raw
    value ``"Bedroom`` (truncated) and any subsequent rewrite
    would corrupt the line. Pin that the splitter walks through
    quoted strings without splitting.
    """
    captured: list[str] = []

    def _capture(raw: str) -> str | None:
        captured.append(raw)
        return None

    rewrite_yaml_scalar(
        'esphome:\n  friendly_name: "Bedroom #2"  # the bedroom\n',
        ("esphome", "friendly_name"),
        _capture,
    )
    assert captured == ['"Bedroom #2"']


def test_rewrite_yaml_scalar_honours_double_quoted_backslash_escape() -> None:
    r"""``\"`` inside a double-quoted scalar doesn't end the quote.

    Our own ``_quote`` emits ``\"`` for friendly names that
    contain a literal ``"`` (``Lamp "Bright"`` → ``"Lamp
    \"Bright\""``). On a *re*-clone of such a value, the splitter
    needs to skip the escape body so the inner ``"`` doesn't read
    as the closer and a later ``\s+#`` doesn't get treated as a
    trailing comment.
    """
    captured: list[str] = []

    def _capture(raw: str) -> str | None:
        captured.append(raw)
        return None

    rewrite_yaml_scalar(
        # The full quoted value includes ``\"`` escapes around
        # ``Bright`` and an embedded ``#`` after the closing
        # quote-escape. Without escape handling the splitter would
        # exit quote mode at the first ``\"``, treat ``Bright`` as
        # plain text, and split at `` #`` — corrupting the value.
        'esphome:\n  friendly_name: "Lamp \\"Bright\\" #2"  # tag\n',
        ("esphome", "friendly_name"),
        _capture,
    )
    assert captured == ['"Lamp \\"Bright\\" #2"']


def test_rewrite_yaml_scalar_honours_single_quoted_doubled_quote_escape() -> None:
    """``''`` inside a single-quoted scalar is a literal quote, not the closer.

    YAML's single-quote escape is ``''`` (doubled). The splitter
    must recognise the doubled-quote pattern as "stay in the
    string" rather than treating the first quote as the closer.
    """
    captured: list[str] = []

    def _capture(raw: str) -> str | None:
        captured.append(raw)
        return None

    rewrite_yaml_scalar(
        "esphome:\n  friendly_name: 'Bob''s Lamp #1'  # primary\n",
        ("esphome", "friendly_name"),
        _capture,
    )
    assert captured == ["'Bob''s Lamp #1'"]


def test_rewrite_yaml_scalar_preserves_quoted_value_on_rewrite_with_trailing_comment() -> None:
    """Rewriting a quoted-with-hash value preserves the trailing comment.

    Pin the round-trip: the value ``"Bedroom #2"`` reads back as
    a single quoted scalar, gets rewritten to a new quoted
    scalar, and the trailing ``# the bedroom`` comment survives.
    """
    yaml = 'esphome:\n  friendly_name: "Bedroom #2"  # the bedroom\n'
    out = rewrite_yaml_scalar(
        yaml,
        ("esphome", "friendly_name"),
        lambda _raw: '"Bedroom #3"',
    )
    assert out == 'esphome:\n  friendly_name: "Bedroom #3"  # the bedroom\n'


def test_rewrite_yaml_scalar_passes_raw_value_to_transform() -> None:
    """Transform sees the value with quotes intact, comment stripped.

    ``rewrite_api_encryption_key`` relies on the
    ``!secret`` / ``${`` prefix check working on the raw value;
    if the helper stripped quotes for the transform, ``!secret``
    would still parse but a future caller looking for a quoted
    sentinel would fail. Pin the contract.
    """
    seen: list[str] = []

    def _capture(raw: str) -> str | None:
        seen.append(raw)
        return None

    rewrite_yaml_scalar(
        'esphome:\n  name: "kitchen"  # primary device\n',
        ("esphome", "name"),
        _capture,
    )
    assert seen == ['"kitchen"']


# ---------------------------------------------------------------------------
# _safe_yaml_scalar / _strip_yaml_quotes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # Plain identifiers / slugs round-trip unquoted.
        ("Kitchen", "Kitchen"),
        ("my-device", "my-device"),
        ("acfloatmonitor32", "acfloatmonitor32"),
        # Embedded sequences that flip a plain scalar into something
        # else MUST be quoted: ``# comment`` (the value would become
        # a comment) and ``: `` (would split into a key/value pair).
        ("Bedroom #2", '"Bedroom #2"'),
        ("Lamp: Bedroom", '"Lamp: Bedroom"'),
        # Leading indicator characters force quoting.
        ("!escaped", '"!escaped"'),
        ("- danger", '"- danger"'),
        ("@host", '"@host"'),
        # Trailing colon would parse as a key with empty value.
        ("Kitchen:", '"Kitchen:"'),
        # Reserved bool / null plain scalars must be quoted to stay strings.
        ("yes", '"yes"'),
        ("Off", '"Off"'),
        ("null", '"null"'),
        ("", '""'),
        # Embedded quotes / backslashes ARE valid in plain scalars
        # (YAML parses them as literal characters). We don't quote
        # for them; only leading indicators / comment markers /
        # key-value splits force quoting.
        ('Lamp "Bright"', 'Lamp "Bright"'),
        ("path\\sub", "path\\sub"),
        # Newlines / tabs become escape sequences inside quotes.
        ("line1\nline2", '"line1\\nline2"'),
    ],
)
def test_safe_yaml_scalar(value: str, expected: str) -> None:
    """Pin the plain-vs-quoted rendering decisions on the user-facing values.

    ``rewrite_friendly_name`` and ``rewrite_name_or_substitution``
    accept arbitrary strings — including ones a YAML parser would
    interpret as comments / structure markers / reserved words.
    Without this normalisation a friendly name like ``Bedroom #2``
    would round-trip as ``Bedroom`` (everything after `` #`` becomes
    a comment) and ``yes`` would parse back as a boolean.
    """
    assert _safe_yaml_scalar(value) == expected


def test_plain_fast_path_is_strict_subset_and_round_trips() -> None:
    """The identifier fast path never disagrees with PyYAML, and output round-trips.

    Fuzzes a deterministic corpus over indicators, control chars,
    digits, whitespace and unicode. ``_plain_is_fast_safe`` returning
    True MUST imply ``_plain_is_safe`` (the PyYAML decision) is also
    True; a violation would emit a value unquoted that the parser
    rejects or rewrites. Every ``_safe_yaml_scalar`` result must also
    survive a re-parse; the round trip is batched into one document per
    chunk so the fuzz stays fast.
    """
    rng = random.Random(20260604)  # noqa: S311, fuzz corpus, not cryptographic
    alphabet = string.ascii_letters + string.digits + "_-./ :#!%@&*,[]{}\"'~+\t\n\r\x00\x0b\x7fé好"

    def _rand() -> str:
        return "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 8)))

    for _ in range(40):
        chunk = [_rand() for _ in range(500)]
        lines = []
        for i, value in enumerate(chunk):
            if _plain_is_fast_safe(value):
                assert _plain_is_safe(value), f"fast path kept {value!r} plain but PyYAML quotes it"
            lines.append(f"k{i}: {_safe_yaml_scalar(value)}")
        parsed = yaml.safe_load("\n".join(lines))
        for i, value in enumerate(chunk):
            assert parsed[f"k{i}"] == value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("kitchen", "kitchen"),
        ('"kitchen"', "kitchen"),
        ("'kitchen'", "kitchen"),
        ("  kitchen  ", "kitchen"),
        ('  "kitchen"  ', "kitchen"),
        # Mismatched / single quote is not stripped.
        ('"kitchen', '"kitchen'),
        ("'kitchen\"", "'kitchen\""),
    ],
)
def test_strip_yaml_quotes(value: str, expected: str) -> None:
    """Pin the quote-strip helper's accept / reject contract.

    Used by ``parse_substitution_ref`` and the rename gate to
    compare an inline value against an unquoted target without
    crashing on unquoted values or eating partial quotes.
    """
    assert _strip_yaml_quotes(value) == expected


# ---------------------------------------------------------------------------
# rewrite_api_encryption_key
# ---------------------------------------------------------------------------


def test_rewrite_api_encryption_key_swaps_literal_value() -> None:
    """Literal key under ``api: -> encryption:`` gets replaced.

    The replacement is rendered double-quoted so a base64 value
    that happens to start with a YAML special character
    (``!``/``%``/``@``/``-``/``?``/``&``/``*``) parses cleanly.
    """
    yaml = 'api:\n  encryption:\n    key: "OLDKEYBASE64=="\n'
    out = rewrite_api_encryption_key(yaml, "NEWKEYBASE64==")
    assert out == ('api:\n  encryption:\n    key: "NEWKEYBASE64=="\n')


def test_rewrite_api_encryption_key_no_api_block_returns_input() -> None:
    """No ``api:`` block at all → no-op."""
    yaml = "esphome:\n  name: kitchen\nwifi:\n  ssid: home\n"
    assert rewrite_api_encryption_key(yaml, "NEW==") == yaml


def test_rewrite_api_encryption_key_no_encryption_block_returns_input() -> None:
    """``api:`` exists but plaintext (no encryption block) → no-op."""
    yaml = "api:\n  password: hunter2\n"
    assert rewrite_api_encryption_key(yaml, "NEW==") == yaml


def test_rewrite_api_encryption_key_skips_secret_indirection() -> None:
    """``key: !secret api_key`` stays untouched.

    The indirection points at content the clone shares with its
    source on disk. Replacing the indirection name with a literal
    here would silently desync the rendered config from
    ``secrets.yaml``.
    """
    yaml = "api:\n  encryption:\n    key: !secret api_key\n"
    assert rewrite_api_encryption_key(yaml, "NEW==") == yaml


def test_rewrite_api_encryption_key_skips_substitution_indirection() -> None:
    """``key: ${api_key}`` stays untouched, same reasoning as ``!secret``."""
    yaml = "api:\n  encryption:\n    key: ${api_key}\n"
    assert rewrite_api_encryption_key(yaml, "NEW==") == yaml


def test_rewrite_api_encryption_key_skips_quoted_substitution_indirection() -> None:
    """``key: "${api_key}"`` stays untouched.

    Same intent as the unquoted ``${...}`` case — the value points
    at a substitution defined elsewhere, so swapping it for a
    fresh literal would silently desync the rendered config.
    Earlier versions only matched the ``${`` prefix on the raw
    quoted value (``"${api_key}"`` doesn't start with ``${``) and
    would falsely overwrite. Strip quotes before the prefix check.
    """
    yaml = 'api:\n  encryption:\n    key: "${api_key}"\n'
    assert rewrite_api_encryption_key(yaml, "NEW==") == yaml


def test_rewrite_api_encryption_key_skips_quoted_secret_indirection() -> None:
    """``key: "!secret api_key"`` stays untouched.

    Same fix as the substitution case — a quoted ``!secret``
    indirection is unusual but valid YAML, and rewriting it would
    desync from the secrets file the source pointed at.
    """
    yaml = 'api:\n  encryption:\n    key: "!secret api_key"\n'
    assert rewrite_api_encryption_key(yaml, "NEW==") == yaml


def test_rewrite_api_encryption_key_ignores_lookalike_outside_encryption() -> None:
    """A ``key:`` under another block (remote_receiver button code) doesn't flip."""
    yaml = (
        "api:\n"
        "  encryption:\n"
        '    key: "OLDKEYBASE64=="\n'
        "remote_receiver:\n"
        "  - platform: rc_switch\n"
        "    key: 0xABCDEF12\n"
    )
    out = rewrite_api_encryption_key(yaml, "NEW==")
    assert 'key: "NEW=="' in out
    assert "key: 0xABCDEF12" in out


def test_rewrite_api_encryption_key_handles_block_with_comments() -> None:
    """Comment-only / blank lines inside ``api: encryption:`` don't confuse the walker."""
    yaml = (
        "api:\n"
        "  # encryption block — generated by the wizard\n"
        "  encryption:\n"
        "\n"
        '    key: "OLDKEYBASE64=="  # do not share\n'
    )
    out = rewrite_api_encryption_key(yaml, "NEW==")
    assert 'key: "NEW=="  # do not share' in out


def test_upsert_api_encryption_key_rewrites_existing_literal() -> None:
    """An existing literal key is overwritten in place, comments intact."""
    yaml = 'api:\n  encryption:\n    key: "OLDKEYBASE64=="  # provisioned\nwifi:\n  ssid: x\n'
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert 'key: "NEW=="  # provisioned' in out
    assert "OLDKEYBASE64" not in out


def test_upsert_api_encryption_key_inserts_key_under_existing_encryption() -> None:
    """A bare ``encryption:`` child gets ``key:`` inserted right below it."""
    yaml = "api:\n  reboot_timeout: 0s\n  encryption:\nwifi:\n  ssid: x\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert out == 'api:\n  reboot_timeout: 0s\n  encryption:\n    key: "NEW=="\nwifi:\n  ssid: x\n'


def test_upsert_api_encryption_key_inserts_encryption_into_existing_api_block() -> None:
    """An ``api:`` block without ``encryption:`` gets both lines at the block tail."""
    yaml = "api:\n  reboot_timeout: 0s\n\nwifi:\n  ssid: x\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert (
        out == 'api:\n  reboot_timeout: 0s\n  encryption:\n    key: "NEW=="\n\nwifi:\n  ssid: x\n'
    )


def test_upsert_api_encryption_key_inserts_into_empty_api_block() -> None:
    """A bare ``api:`` header gets the encryption block as its only child."""
    yaml = "esphome:\n  name: x\n\napi:\n\nwifi:\n  ssid: x\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert 'api:\n  encryption:\n    key: "NEW=="\n\nwifi:' in out


def test_upsert_api_encryption_key_prepends_block_when_no_anchor_block() -> None:
    """With none of the anchor blocks present, a full block lands above the existing content."""
    yaml = "wifi:\n  ssid: x\n\nlogger:\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert out.startswith('api:\n  encryption:\n    key: "NEW=="\n\n')
    assert out.endswith(yaml)


def test_upsert_api_encryption_key_inserts_block_below_esphome() -> None:
    """With no ``api:`` block, the new one lands right below the ``esphome:`` block."""
    yaml = "substitutions:\n  name: x\n\nesphome:\n  name: ${name}\n\nwifi:\n  ssid: x\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert out == (
        "substitutions:\n  name: x\n\nesphome:\n  name: ${name}\n\n"
        'api:\n  encryption:\n    key: "NEW=="\n\nwifi:\n  ssid: x\n'
    )


def test_upsert_api_encryption_key_inserts_block_after_a_trailing_esphome() -> None:
    """An ``esphome:`` block that ends the file gets the api block appended below it."""
    out = upsert_api_encryption_key("esphome:\n  name: x\n", "NEW==")
    assert out == 'esphome:\n  name: x\n\napi:\n  encryption:\n    key: "NEW=="\n'


def test_upsert_api_encryption_key_keeps_a_section_comment_with_the_next_block() -> None:
    """A column-0 comment above the next block stays with that block; api lands above it."""
    yaml = "esphome:\n  name: x\n\n# ---- networking ----\n\nwifi:\n  ssid: x\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert out == (
        'esphome:\n  name: x\n\napi:\n  encryption:\n    key: "NEW=="\n\n'
        "# ---- networking ----\n\nwifi:\n  ssid: x\n"
    )


def test_upsert_api_encryption_key_falls_back_to_the_packages_block() -> None:
    """With ``esphome:`` living in the package, the block follows ``packages:`` instead."""
    yaml = "substitutions:\n  name: x\n\npackages:\n  a: github://x/y.yaml\n\nwifi:\n  ssid: x\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert out == (
        "substitutions:\n  name: x\n\npackages:\n  a: github://x/y.yaml\n\n"
        'api:\n  encryption:\n    key: "NEW=="\n\nwifi:\n  ssid: x\n'
    )


def test_upsert_api_encryption_key_falls_back_to_the_substitutions_block() -> None:
    """An unreadable ``packages:`` and no ``esphome:`` leave ``substitutions:`` as the anchor."""
    yaml = "substitutions:\n  name: x\n\npackages: !include pkgs.yaml\n\nwifi:\n  ssid: x\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert out == (
        'substitutions:\n  name: x\n\napi:\n  encryption:\n    key: "NEW=="\n\n'
        "packages: !include pkgs.yaml\n\nwifi:\n  ssid: x\n"
    )


def test_upsert_api_encryption_key_prepends_when_esphome_is_an_inline_value() -> None:
    """An ``esphome:`` header the walker cannot read falls back to prepending the block."""
    yaml = "esphome: !include base.yaml\n\nwifi:\n  ssid: x\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert out.startswith('api:\n  encryption:\n    key: "NEW=="\n\n')
    assert out.endswith(yaml)


def test_upsert_api_encryption_key_anchors_below_doc_marker() -> None:
    """The prepended block lands after ``---`` so the document still parses."""
    yaml = "---\nwifi:\n  ssid: x\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert out.startswith("---\napi:\n")


def test_upsert_api_encryption_key_leaves_secret_indirection_alone() -> None:
    """A ``!secret`` key refuses the rewrite by returning the input unchanged."""
    yaml = "api:\n  encryption:\n    key: !secret api_key\n"
    assert upsert_api_encryption_key(yaml, "NEW==") == yaml


def test_upsert_api_encryption_key_leaves_substitution_indirection_alone() -> None:
    """A ``${var}`` key refuses the rewrite by returning the input unchanged."""
    yaml = "api:\n  encryption:\n    key: ${api_key}\n"
    assert upsert_api_encryption_key(yaml, "NEW==") == yaml


def test_upsert_api_encryption_key_rejects_inline_api_value() -> None:
    """Flow-style ``api: {...}`` raises instead of guessing at an edit."""
    yaml = "api: {reboot_timeout: 0s}\n"
    with pytest.raises(YamlUpsertNotSupportedError):
        upsert_api_encryption_key(yaml, "NEW==")


def test_upsert_api_encryption_key_rejects_inline_encryption_value() -> None:
    """Flow-style ``encryption: {...}`` raises instead of guessing at an edit."""
    yaml = "api:\n  encryption: {key: OLD==}\n"
    with pytest.raises(YamlUpsertNotSupportedError):
        upsert_api_encryption_key(yaml, "NEW==")


def test_upsert_api_encryption_key_ignores_encryption_inside_list() -> None:
    """An ``encryption`` mapping nested in a list item is not the api child."""
    yaml = "api:\n  actions:\n    - action: x\n      encryption: y\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert "encryption: y" in out
    expected = yaml + '  encryption:\n    key: "NEW=="\n'
    assert out == expected


def test_upsert_api_encryption_key_handles_missing_final_newline() -> None:
    """An end-of-file insert must not splice onto a bare last line."""
    out = upsert_api_encryption_key("esphome:\n  name: x\napi:\n  reboot_timeout: 0s", "NEW==")
    assert out.endswith('api:\n  reboot_timeout: 0s\n  encryption:\n    key: "NEW=="\n')
    out = upsert_api_encryption_key("api:\n  encryption:", "NEW==")
    assert out == 'api:\n  encryption:\n    key: "NEW=="\n'
    assert _strip_yaml_quotes(read_yaml_scalar(out, ("api", "encryption", "key"))) == "NEW=="


def test_upsert_api_encryption_key_preserves_crlf_line_endings() -> None:
    """Inserted lines match a CRLF file's endings."""
    yaml = "api:\r\n  reboot_timeout: 0s\r\n"
    out = upsert_api_encryption_key(yaml, "NEW==")
    assert out == 'api:\r\n  reboot_timeout: 0s\r\n  encryption:\r\n    key: "NEW=="\r\n'


def test_upsert_api_encryption_key_is_idempotent() -> None:
    """A second pass with the same key is a no-op for every insert shape."""
    for text in (
        'api:\n  encryption:\n    key: "OLD=="\n',
        "api:\n  encryption:\n",
        "api:\n",
        "wifi:\n  ssid: x\n",
    ):
        once = upsert_api_encryption_key(text, "NEW==")
        assert upsert_api_encryption_key(once, "NEW==") == once


def test_generate_api_encryption_key_yields_distinct_base64_values() -> None:
    """Two consecutive calls must return different keys (cryptographic randomness)."""
    a = generate_api_encryption_key()
    b = generate_api_encryption_key()
    assert a != b
    # 32 raw bytes → 44 base64 chars including padding.
    assert len(a) == 44
    assert len(b) == 44


# ---------------------------------------------------------------------------
# merge_component_yaml
# ---------------------------------------------------------------------------


def test_generate_component_yaml_preserves_lambda_filter_tag() -> None:
    """A templatable filter lambda sentinel emits as a ``!lambda |-`` block."""
    component = _component(component_id="sensor.template", category="sensor")
    fields: dict[str, Any] = {
        "name": "Test Sensor",
        "filters": [{"multiply": {"_lambda": "return 0.01;", "_tag": "!lambda"}}],
    }

    result = generate_component_yaml(component, fields)

    assert "      - multiply: !lambda |-\n          return 0.01;" in result
    # No sentinel leak as a nested mapping.
    assert "_lambda" not in result
    # The emitted block is valid YAML once the ``!lambda`` tag is known.
    loader = type("_LambdaLoader", (yaml.SafeLoader,), {})
    loader.add_constructor("!lambda", lambda ldr, node: ldr.construct_scalar(node))
    loaded = yaml.load(result, Loader=loader)  # noqa: S506 - scoped test loader
    assert loaded["sensor"][0]["filters"][0]["multiply"] == "return 0.01;"


def test_generate_component_yaml_quotes_flow_significant_list_items() -> None:
    """List items holding ``,`` or brackets round-trip as single flow-sequence elements."""
    component = _component(component_id="sensor.template", category="sensor")
    items = ["a,b", "x]", "{y", "[z", "w}", "plain"]

    result = generate_component_yaml(component, {"name": "Test Sensor", "tags": items})

    assert yaml.safe_load(result)["sensor"][0]["tags"] == items


def test_format_flow_yaml_value_quotes_unquoted_flow_significant_string() -> None:
    """A flow-significant string the scalar formatter left plain gets quoted."""
    with patch.object(yaml_component, "_format_yaml_value", side_effect=str):
        assert _format_flow_yaml_value("a,b") == '"a,b"'
        assert _format_flow_yaml_value("plain") == "plain"


def test_generate_component_yaml_preserves_direct_lambda_field_tag() -> None:
    """A scalar field holding a lambda sentinel emits a multi-line ``!lambda |-`` block."""
    component = _component(component_id="sensor.template", category="sensor")
    fields: dict[str, Any] = {
        "name": "Test Sensor",
        "lambda": {"_lambda": "auto x = id(t).state;\nreturn x + 1;", "_tag": "!lambda"},
    }

    result = generate_component_yaml(component, fields)

    assert "    lambda: !lambda |-\n      auto x = id(t).state;\n      return x + 1;" in result
    assert "_lambda" not in result


def test_generate_component_yaml_skips_name_autofill_without_name_field() -> None:
    """A ``platform_type`` sub-block whose sub-schema omits ``name`` gets only an id."""
    pipeline = ConfigEntry(
        key="announcement_pipeline",
        type=ConfigEntryType.NESTED,
        label="Announcement Pipeline",
        platform_type="speaker",
        config_entries=[
            ConfigEntry(key="speaker", type=ConfigEntryType.ID, label="Speaker"),
            ConfigEntry(key="id", type=ConfigEntryType.ID, label="ID"),
        ],
    )
    component = ComponentCatalogEntry(
        id="media_player.speaker",
        name="Speaker Audio Media Player",
        description="",
        category="media_player",
        config_entries=[pipeline],
    )

    result = generate_component_yaml(
        component,
        {"name": "My Speaker", "announcement_pipeline": {"speaker": "spk"}},
    )

    assert "announcement_pipeline:" in result
    assert "speaker: spk" in result
    assert "id: speaker_my_speaker_announcement_pipeline" in result
    # The label-derived name must not leak into the name-less sub-block.
    assert "name: Announcement Pipeline" not in result


def test_merge_component_yaml_appends_first_platform_block() -> None:
    """First sensor in a YAML with no ``sensor:`` section gets appended.

    The splice helper returns ``None`` when there's no existing
    domain block, and the caller falls through to ``_append_block``.
    """
    component = _component(component_id="sensor.dht", category="sensor")
    fields: dict[str, Any] = {"pin": "GPIO4", "name": "Temp"}

    result = merge_component_yaml("esphome:\n  name: kitchen\n", component, fields)

    # New top-level ``sensor:`` block follows the existing esphome block.
    assert "esphome:\n  name: kitchen\n" in result
    assert "sensor:\n  - platform: dht\n" in result


def test_merge_component_yaml_splices_second_sensor_into_existing_block() -> None:
    """Two sensors land under one ``sensor:`` block, not two.

    Without the splice, repeated add-component calls on the same
    domain would produce duplicate top-level keys. ESPHome would
    reject the second with a duplicate-key error.
    """
    component = _component(component_id="sensor.dht", category="sensor")
    fields: dict[str, Any] = {"pin": "GPIO4", "name": "Inside"}

    existing = "esphome:\n  name: kitchen\n\nsensor:\n  - platform: bme280\n    address: 0x76\n"
    result = merge_component_yaml(existing, component, fields)

    # Only one ``sensor:`` block — the new entry is a sibling list item.
    assert result.count("sensor:\n") == 1
    assert "  - platform: bme280" in result
    assert "  - platform: dht" in result
    # New item appears after the existing one (insertion order preserved).
    assert result.index("- platform: bme280") < result.index("- platform: dht")


def test_merge_component_yaml_preserves_following_blocks_after_splice() -> None:
    """Blocks after the spliced ``sensor:`` block survive unmoved.

    The walk-forward logic stops at the first column-zero
    alphabetic line; this test guards against a regression that
    would slurp the trailing block into the splice.
    """
    component = _component(component_id="sensor.dht", category="sensor")
    fields: dict[str, Any] = {"pin": "GPIO4", "name": "Inside"}

    existing = (
        "esphome:\n  name: kitchen\n\n"
        "sensor:\n  - platform: bme280\n    address: 0x76\n\n"
        "logger:\n  level: DEBUG\n"
    )
    result = merge_component_yaml(existing, component, fields)
    assert result.endswith("logger:\n  level: DEBUG\n")
    assert result.count("sensor:\n") == 1


def test_merge_component_yaml_splice_stops_at_dot_prefixed_key() -> None:
    """A dot-prefixed anchor block after the domain block ends the splice range."""
    component = _component(component_id="sensor.dht", category="sensor")
    fields: dict[str, Any] = {"pin": "GPIO4", "name": "Inside"}

    existing = (
        "esphome:\n  name: kitchen\n\n"
        "sensor:\n  - platform: bme280\n    address: 0x76\n\n"
        ".defaultfilters:\n  - &throttle_time\n    throttle: 60s\n"
    )
    result = merge_component_yaml(existing, component, fields)

    assert result.endswith(".defaultfilters:\n  - &throttle_time\n    throttle: 60s\n")
    assert result.index("- platform: dht") < result.index(".defaultfilters:")


def test_merge_component_yaml_appends_non_platform_component() -> None:
    """A non-platform component (e.g. ``i2c``) emits as a top-level mapping.

    These carry a bare (undotted) id and no ``platform`` key, so they
    always fall through to the plain-append path.
    """
    component = _component(component_id="i2c", category=ComponentCategory.BUS)
    fields: dict[str, Any] = {"sda": "GPIO21", "scl": "GPIO22"}

    existing = "esphome:\n  name: kitchen\n"
    result = merge_component_yaml(existing, component, fields)

    assert "i2c:\n  sda: GPIO21\n  scl: GPIO22\n" in result
    # Existing block wasn't touched.
    assert result.startswith("esphome:\n  name: kitchen\n")


def test_merge_component_yaml_noops_when_singleton_already_present() -> None:
    """A singleton whose block already exists is left untouched, not duplicated."""
    component = _component(component_id="ethernet", category=ComponentCategory.CORE)
    existing = "ethernet:\n  type: LAN8720\n  phy_addr: 0\n"

    result = merge_component_yaml(existing, component, {"type": "W5500"})

    assert result == existing
    assert result.count("ethernet:") == 1


def test_merge_component_yaml_appends_singleton_when_absent() -> None:
    """An absent singleton is appended once."""
    component = _component(component_id="ethernet", category=ComponentCategory.CORE)
    existing = "esphome:\n  name: kitchen\n"

    result = merge_component_yaml(existing, component, {"type": "LAN8720"})

    assert result.count("ethernet:") == 1
    assert "ethernet:\n  type: LAN8720\n" in result
    assert result.startswith("esphome:\n  name: kitchen\n")


def test_merge_component_yaml_noops_when_platform_id_already_defined() -> None:
    """Re-adding a platform entry whose id is already defined is a no-op (no ``ID redefined``)."""
    component = _component(component_id="output.ledc", category="output")
    existing = "output:\n  - platform: ledc\n    pin: 18\n    id: buzzer_output\n"

    result = merge_component_yaml(existing, component, {"pin": 18, "id": "buzzer_output"})

    assert result == existing
    assert result.count("id: buzzer_output") == 1


def test_merge_component_yaml_noops_when_multi_conf_id_already_defined() -> None:
    """Re-adding a multi_conf entry whose id is already defined is a no-op."""
    component = _component(component_id="rtttl", category=ComponentCategory.CORE, multi_conf=True)
    existing = "rtttl:\n  - output: buzzer_output\n    id: rtttl_player\n"

    result = merge_component_yaml(
        existing, component, {"output": "buzzer_output", "id": "rtttl_player"}
    )

    assert result == existing
    assert result.count("id: rtttl_player") == 1


def test_merge_component_yaml_splices_platform_when_id_is_new() -> None:
    """A distinct id still splices a second entry — dedup keys on id, not on domain."""
    component = _component(component_id="output.ledc", category="output")
    existing = "output:\n  - platform: ledc\n    pin: 18\n    id: buzzer_output\n"

    result = merge_component_yaml(existing, component, {"pin": 19, "id": "second_output"})

    assert result.count("output:\n") == 1
    assert "id: buzzer_output" in result
    assert "id: second_output" in result


def test_merge_component_yaml_splice_handles_trailing_blank_lines() -> None:
    """Splice keeps the trailing blank line(s) before the next block.

    ``_splice_into_domain_block`` trims trailing blank lines from
    the domain block before inserting, then re-emits them. Without
    that, every splice would either eat blank lines or pile new
    ones on, drifting formatting on every add.
    """
    component = _component(component_id="sensor.dht", category="sensor")
    fields: dict[str, Any] = {"pin": "GPIO4", "name": "Inside"}

    existing = (
        "esphome:\n  name: kitchen\n\n"
        "sensor:\n  - platform: bme280\n    address: 0x76\n\n\n"
        "logger:\n"
    )
    result = merge_component_yaml(existing, component, fields)
    # Both sensors land inside the block, blank lines before the
    # next top-level block are preserved (no run-on into ``logger:``).
    sensor_block_end = result.index("logger:")
    sensor_block = result[:sensor_block_end]
    assert "- platform: bme280" in sensor_block
    assert "- platform: dht" in sensor_block


def test_merge_component_yaml_splices_into_zero_indented_list() -> None:
    """The new item adopts a column-0 dash indent so the result stays parseable."""
    component = _component(component_id="switch.gpio", category="switch")
    fields: dict[str, Any] = {"pin": "GPIO11"}

    existing = "switch:\n- platform: template\n  name: a\n"
    result = merge_component_yaml(existing, component, fields)

    assert "\n- platform: gpio\n  pin: GPIO11\n" in result
    assert len(yaml.safe_load(result)["switch"]) == 2


def test_merge_component_yaml_splices_into_four_space_list() -> None:
    """The new item adopts a 4-space dash indent so the result stays parseable."""
    component = _component(component_id="switch.gpio", category="switch")
    fields: dict[str, Any] = {"pin": "GPIO11"}

    existing = "switch:\n    - platform: template\n      name: a\n"
    result = merge_component_yaml(existing, component, fields)

    assert "\n    - platform: gpio\n      pin: GPIO11\n" in result
    assert len(yaml.safe_load(result)["switch"]) == 2


def test_merge_component_yaml_splices_into_comment_only_block() -> None:
    """A body with no list item falls back to the canonical dash indent."""
    component = _component(component_id="switch.gpio", category="switch")
    fields: dict[str, Any] = {"pin": "GPIO11"}

    existing = "switch:\n  # populated later\n"
    result = merge_component_yaml(existing, component, fields)

    assert "\n  - platform: gpio\n    pin: GPIO11\n" in result
    assert len(yaml.safe_load(result)["switch"]) == 1


@pytest.mark.parametrize(
    ("dash_indent", "existing"),
    [
        pytest.param(
            "",
            "binary_sensor:\n- platform: template\n  name: a\n  filters:\n  - delayed_off: 5ms\n",
            id="zero_indent",
        ),
        pytest.param(
            "    ",
            "binary_sensor:\n"
            "    - platform: template\n"
            "      name: a\n"
            "      filters:\n"
            "        - delayed_off: 5ms\n",
            id="four_space",
        ),
    ],
)
def test_merge_component_yaml_splices_multi_level_item(dash_indent: str, existing: str) -> None:
    """Every nesting level of a spliced multi-level item stays parseable and intact."""
    component = _component(component_id="binary_sensor.gpio", category="binary_sensor")
    fields: dict[str, Any] = {
        "pin": {"number": "GPIO11", "mode": {"input": True}},
        "filters": [{"delayed_on": "10ms"}],
    }

    result = merge_component_yaml(existing, component, fields)

    expected_item = (
        f"{dash_indent}- platform: gpio\n"
        f"{dash_indent}  pin:\n"
        f"{dash_indent}    number: GPIO11\n"
        f"{dash_indent}    mode:\n"
        f"{dash_indent}      input: true\n"
        f"{dash_indent}  filters:\n"
        f"{dash_indent}    - delayed_on: 10ms\n"
    )
    assert expected_item in result
    assert yaml.safe_load(result)["binary_sensor"] == [
        {"platform": "template", "name": "a", "filters": [{"delayed_off": "5ms"}]},
        {
            "platform": "gpio",
            "pin": {"number": "GPIO11", "mode": {"input": True}},
            "filters": [{"delayed_on": "10ms"}],
        },
    ]


@pytest.mark.parametrize(
    "body",
    [
        pytest.param([], id="empty"),
        pytest.param(["  # populated later\n"], id="comment_only"),
        pytest.param(["  key: value\n"], id="mapping_body"),
    ],
)
def test_list_item_indent_falls_back_to_canonical(body: list[str]) -> None:
    """A body with no list item yields the canonical dash indent."""
    lines = ["switch:\n", *body]
    assert _list_item_indent(lines, 0, len(lines)) == ESPHOME_YAML_INDENT


def test_splice_into_domain_block_preserves_blank_lines_in_item() -> None:
    """Blank lines inside the generated item survive the re-indent."""
    existing = "switch:\n- platform: template\n  name: a\n"
    block = "switch:\n  - platform: gpio\n\n    pin: GPIO11\n"
    result = _splice_into_domain_block(existing, "switch", block)

    assert result is not None
    assert "\n- platform: gpio\n\n  pin: GPIO11\n" in result


def test_merge_component_yaml_multi_conf_non_canonical_list() -> None:
    """A ``multi_conf`` splice follows the existing list's 4-space dash indent."""
    component = _component(component_id="rtttl", category=ComponentCategory.MISC, multi_conf=True)

    existing = "rtttl:\n    - id: rtttl_1\n      output: out1\n"
    result = merge_component_yaml(existing, component, {"id": "rtttl_2", "output": "buzz"})

    assert "\n    - id: rtttl_2\n      output: buzz\n" in result
    assert len(yaml.safe_load(result)["rtttl"]) == 2


def test_merge_component_yaml_adds_a_second_spi_bus() -> None:
    """Two ``spi`` buses coexist as a list — the CYD display + touch case.

    ``spi`` is ``multi_conf`` (a display bus and a separate touch bus on
    different pins), so a second add must splice a list item, not no-op on the
    already-present ``spi:`` block.
    """
    component = _component(component_id="spi", category=ComponentCategory.BUS, multi_conf=True)

    config = merge_component_yaml(
        "esphome:\n  name: cyd\n",
        component,
        {"id": "lcd_spi", "clk_pin": 14, "mosi_pin": 13},
    )
    config = merge_component_yaml(
        config,
        component,
        {"id": "touch_spi", "clk_pin": 25, "mosi_pin": 32, "miso_pin": 39},
    )

    buses = yaml.safe_load(config)["spi"]
    assert [b["id"] for b in buses] == ["lcd_spi", "touch_spi"]


def test_merge_component_yaml_accepts_incomplete_draft() -> None:
    """A syntactically broken draft is appended-merged, not rejected."""
    component = _component(component_id="i2c", category=ComponentCategory.BUS)
    fields: dict[str, Any] = {"sda": "GPIO21", "scl": "GPIO22"}

    # Unterminated quote + dangling key — invalid YAML mid-edit.
    broken = 'esphome:\n  name: "kitch\nsensor:\n  - platform:\n'
    result = merge_component_yaml(broken, component, fields)

    assert broken in result
    assert "i2c:\n  sda: GPIO21\n  scl: GPIO22\n" in result


@pytest.mark.parametrize("category", ["output", "switch"])
def test_merge_component_yaml_splices_other_platform_categories(
    category: str,
) -> None:
    """Splice works across platform domains, not just ``sensor``.

    Pin a couple of representative domains so a regression that
    hardcodes the splice to one domain shows up in CI. Add new ones
    if a future bug points at a specific domain.
    """
    component_id = f"{category}.gpio"
    component = _component(component_id=component_id, category=category)
    fields: dict[str, Any] = {"pin": "GPIO4", "id": ""}

    existing = f"esphome:\n  name: kitchen\n\n{category}:\n  - platform: ledc\n    pin: GPIO5\n"
    result = merge_component_yaml(existing, component, fields)
    assert result.count(f"{category}:\n") == 1
    assert "- platform: ledc" in result
    assert "- platform: gpio" in result


def test_merge_component_yaml_umbrella_entry_emits_legacy_bare_mapping() -> None:
    """A bare-id entry with an entity category (the ``ota`` umbrella) is not a platform.

    The legacy bare-mapping form is what the umbrella documents;
    ``- platform: ota`` names a platform that doesn't exist.
    """
    component = _component(component_id="ota", category="ota")

    result = merge_component_yaml("esphome:\n  name: kitchen\n", component, {})
    assert "ota:" in result
    assert "- platform: ota" not in result

    # Re-adding over an existing ota block is a no-op, not a duplicate key.
    existing = "esphome:\n  name: kitchen\n\nota:\n  - platform: esphome\n"
    assert merge_component_yaml(existing, component, {}) == existing


_RTTTL_MAPPING = "rtttl:\n  id: rtttl_1\n  output: buzz\n"
_RTTTL_LIST = "rtttl:\n  - id: rtttl_1\n    output: buzz\n  - id: rtttl_2\n    output: buzz\n"


@pytest.mark.parametrize(
    ("existing", "new_id", "expected_ids", "expected_suffix"),
    [
        pytest.param(
            "esphome:\n  name: kitchen\n",
            "rtttl_1",
            ["rtttl_1"],
            "rtttl:\n  - id: rtttl_1\n    output: buzz\n",
            id="first_add_emits_list",
        ),
        pytest.param(
            f"esphome:\n  name: kitchen\n\n{_RTTTL_MAPPING}",
            "rtttl_2",
            ["rtttl_1", "rtttl_2"],
            None,
            id="second_add_converts_mapping_to_list",
        ),
        pytest.param(
            f"esphome:\n  name: kitchen\n\n{_RTTTL_LIST}",
            "rtttl_3",
            ["rtttl_1", "rtttl_2", "rtttl_3"],
            None,
            id="third_add_splices_into_list",
        ),
        pytest.param(
            f"esphome:\n  name: kitchen\n\n{_RTTTL_MAPPING}\nlogger:\n  level: DEBUG\n",
            "rtttl_2",
            ["rtttl_1", "rtttl_2"],
            "logger:\n  level: DEBUG\n",
            id="trailing_block_survives_conversion",
        ),
    ],
)
def test_merge_component_yaml_multi_conf(
    existing: str,
    new_id: str,
    expected_ids: list[str],
    expected_suffix: str | None,
) -> None:
    """Repeated adds of a ``multi_conf`` component splice under one block."""
    component = _component(component_id="rtttl", category=ComponentCategory.MISC, multi_conf=True)
    result = merge_component_yaml(existing, component, {"id": new_id, "output": "buzz"})

    assert result.count("rtttl:\n") == 1
    positions = [result.index(stem) for stem in expected_ids]
    assert positions == sorted(positions)
    if len(expected_ids) > 1:
        for stem in expected_ids:
            assert f"- id: {stem}\n" in result
    if expected_suffix is not None:
        assert expected_suffix in result


def test_merge_component_yaml_singleton_without_multi_conf_is_noop_when_present() -> None:
    """A ``multi_conf=False`` non-platform component already present is a no-op."""
    component = _component(component_id="wifi", category=ComponentCategory.MISC, multi_conf=False)
    existing = "esphome:\n  name: kitchen\n\nwifi:\n  ssid: other\n"
    result = merge_component_yaml(existing, component, {"ssid": "home"})

    assert result == existing
    assert result.count("wifi:\n") == 1


def test_splice_into_multi_conf_block_rejects_mismatched_header() -> None:
    """A *block* whose header doesn't match ``comp_id`` returns ``None``."""
    existing = "rtttl:\n  id: rtttl_1\n  output: buzz\n"
    block = "wifi:\n  ssid: home\n"
    assert _splice_into_multi_conf_block(existing, "rtttl", block) is None


def test_normalize_multi_conf_block_skips_comments_above_list_form() -> None:
    """A leading ``#`` comment above an existing ``- `` item doesn't trigger a rewrite."""
    component = _component(component_id="rtttl", category=ComponentCategory.MISC, multi_conf=True)
    existing = "rtttl:\n  # buzzers for the kitchen\n  - id: rtttl_1\n    output: buzz\n"
    result = merge_component_yaml(existing, component, {"id": "rtttl_2", "output": "buzz"})
    assert "  # buzzers for the kitchen" in result
    assert result.count("rtttl:\n") == 1
    assert "  - id: rtttl_1" in result
    assert "  - id: rtttl_2" in result


def test_merge_component_yaml_lands_above_a_trailing_banner() -> None:
    component = _component(component_id="rtttl", category=ComponentCategory.MISC, multi_conf=True)
    existing = "rtttl:\n  - id: rtttl_1\n    output: buzz\n# --- logging ---\nlogger:\n"
    result = merge_component_yaml(existing, component, {"id": "rtttl_2", "output": "buzz"})
    assert result.endswith("  - id: rtttl_2\n    output: buzz\n# --- logging ---\nlogger:\n")


def test_normalize_multi_conf_block_keeps_a_leading_comment_at_the_marker_indent() -> None:
    existing = "rtttl:\n  # buzzer notes\n  id: rtttl_1\n  output: buzz\n"
    assert _normalize_multi_conf_block(existing, "rtttl") == (
        "rtttl:\n  # buzzer notes\n  - id: rtttl_1\n    output: buzz\n"
    )


def test_normalize_multi_conf_block_leaves_an_empty_body_alone() -> None:
    existing = "rtttl:\n  # nothing yet\nlogger:\n"
    assert _normalize_multi_conf_block(existing, "rtttl") is existing


def test_normalize_multi_conf_block_treats_bare_dash_as_list_form() -> None:
    """A body whose head line is a bare ``-`` is already list-form."""
    component = _component(component_id="rtttl", category=ComponentCategory.MISC, multi_conf=True)
    existing = "rtttl:\n  -\n    id: rtttl_1\n    output: buzz\n"
    result = merge_component_yaml(existing, component, {"id": "rtttl_2", "output": "buzz"})
    assert result.count("rtttl:\n") == 1
    assert "  -\n    id: rtttl_1" in result
    assert "  - id: rtttl_2\n" in result


def test_merge_component_yaml_multi_conf_preserves_leading_comment() -> None:
    """A leading ``#`` comment in the mapping body keeps its key as the list head."""
    component = _component(component_id="rtttl", category=ComponentCategory.MISC, multi_conf=True)
    existing = "rtttl:\n  # buzzer notes\n  id: rtttl_1\n  output: buzz\n"
    result = merge_component_yaml(existing, component, {"id": "rtttl_2", "output": "buzz"})

    assert "# buzzer notes" in result
    assert "  - # " not in result
    assert "  - id: rtttl_1\n" in result
    assert "  - id: rtttl_2\n" in result


def test_mapping_body_to_list_item_preserves_blank_lines() -> None:
    """Blank lines inside the mapping body survive the list conversion.

    Vertical spacing the user put between fields shouldn't collapse
    when the block flips to list form.
    """
    body = ["  id: rtttl_1", "", "  output: buzz"]
    assert _mapping_body_to_list_item(body) == [
        "  - id: rtttl_1",
        "",
        "    output: buzz",
    ]


def test_mapping_body_to_list_item_single_space_body() -> None:
    """A 1-space-indented body still gets the ``- `` marker, re-emitted canonically."""
    body = [" sda: GPIO21", " scl: GPIO22"]
    assert _mapping_body_to_list_item(body) == [
        "  - sda: GPIO21",
        "    scl: GPIO22",
    ]


def test_merge_component_yaml_multi_conf_single_space_mapping_body() -> None:
    """A 1-space mapping body normalises to list form and the merge stays parseable."""
    component = _component(component_id="rtttl", category=ComponentCategory.MISC, multi_conf=True)

    existing = "rtttl:\n id: rtttl_1\n output: out1\n"
    result = merge_component_yaml(existing, component, {"id": "rtttl_2", "output": "buzz"})

    parsed = yaml.safe_load(result)["rtttl"]
    assert [item["id"] for item in parsed] == ["rtttl_1", "rtttl_2"]


def test_generate_component_yaml_multi_conf_emits_list_form() -> None:
    """A ``multi_conf`` component's first entry renders as a ``- `` list item."""
    component = _component(component_id="globals", category=ComponentCategory.MISC, multi_conf=True)
    out = generate_component_yaml(component, {"id": "g1", "type": "int", "initial_value": "0"})
    assert out.startswith("globals:\n  - id: g1\n")
    assert "    type: int" in out
    assert "    initial_value:" in out


def test_generate_component_yaml_singleton_emits_mapping_form() -> None:
    """A non-``multi_conf`` singleton stays a bare mapping (no ``- ``)."""
    component = _component(component_id="wifi", category=ComponentCategory.MISC, multi_conf=False)
    out = generate_component_yaml(component, {"ssid": "home"})
    assert out == "wifi:\n  ssid: home"


def test_generate_component_yaml_surfaces_name_and_id_after_platform() -> None:
    """Trailing ``name``/``id`` fields are emitted right after the ``- platform:`` line."""
    component = _component(component_id="sensor.dht", category="sensor")
    out = generate_component_yaml(component, {"pin": "GPIO4", "name": "Temp", "id": "temp_1"})
    assert out.splitlines() == [
        "sensor:",
        "  - platform: dht",
        "    name: Temp",
        "    id: temp_1",
        "    pin: GPIO4",
    ]


def test_generate_component_yaml_surfaces_id_first_in_mapping_form() -> None:
    """A trailing ``id`` in fields is emitted as the first mapping key."""
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"foo": 1, "id": "myc_1"})
    assert out == "myc:\n  id: myc_1\n  foo: 1"


def test_generate_component_yaml_surfaces_id_first_in_multi_conf_list_form() -> None:
    """A trailing ``id`` in fields leads the ``- `` list item."""
    component = _component(component_id="globals", category=ComponentCategory.MISC, multi_conf=True)
    out = generate_component_yaml(component, {"type": "int", "id": "g1"})
    assert out.startswith("globals:\n  - id: g1\n    type: int")


def test_generate_component_yaml_first_defined_id_is_the_surfaced_parent_id() -> None:
    """``_first_defined_id`` sees the entry-level id, not an earlier nested one."""
    component = _component(component_id="sensor.hlw8012", category="sensor")
    out = generate_component_yaml(component, {"current": {"id": "amps"}, "id": "plug"})
    assert _first_defined_id(out) == "plug"


# ---------------------------------------------------------------------------
# generate_component_yaml — value formatting
# ---------------------------------------------------------------------------
# These tests pin the YAML literal that each Python value type
# renders to, by driving ``generate_component_yaml`` end-to-end.
# Going through the public function (rather than the private
# ``_format_yaml_value`` helper) anchors the contract on what the
# frontend actually sees in the generated block — a future refactor
# that swaps the internal helper out for orjson / PyYAML / a real
# emitter shouldn't need to rewrite any of these.


def test_generate_component_yaml_emits_bool_true_lowercase() -> None:
    """``True`` renders as bare ``true`` — ESPHome's canonical bool literal.

    YAML 1.2 also accepts ``True`` / ``TRUE``; ESPHome itself only
    emits the lowercase forms, so pin that. The Python ``str(True)``
    repr would write ``True`` and disagree with every other emitter
    in the toolchain.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"enabled": True})
    assert "  enabled: true" in out


def test_generate_component_yaml_emits_bool_false_lowercase() -> None:
    """``False`` renders as bare ``false``, not ``False``.

    Pinned separately from ``True`` because the ``_format_yaml_value``
    branch is a single ternary — a regression that swapped the
    branches (``"false" if value else "true"``) would still pass a
    True-only test.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"enabled": False})
    assert "  enabled: false" in out


@pytest.mark.parametrize("keyword", ["true", "false", "null", "yes", "no", "on", "off", "~", ""])
def test_generate_component_yaml_quotes_yaml_keyword_strings(keyword: str) -> None:
    """Strings whose value is a YAML 1.1 boolean keyword get quoted.

    Without quoting, ``state: on`` parses back as ``True``, not the
    string ``"on"`` — the classic YAML 1.1 footgun. ESPHome accepts
    these as enum values for several components (e.g. light states),
    so the helper has to disambiguate. ``null`` / ``yes`` / ``no``
    follow the same logic; pin every keyword in the helper's
    allowlist so a regression that drops one shows up here. ``~`` and
    the empty string round-trip as YAML null, same class of bug as
    #901 for any field validating as a strict string.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"state": keyword})
    assert f'  state: "{keyword}"' in out


@pytest.mark.parametrize(
    "value",
    ["foo:bar", "foo #bar", "!include common.yaml", "%"],
    ids=["colon", "hash", "tag-prefix", "percent"],
)
def test_generate_component_yaml_quotes_strings_with_special_chars(value: str) -> None:
    """Strings PyYAML can't emit plain — ``:`` / `` #`` / leading ``!`` / ``%`` — get quoted.

    ``:`` opens a mapping value, `` #`` opens a comment, ``!``
    introduces a tag. ``%`` is the regression case from issue #675 —
    a humidity sensor's ``unit_of_measurement: "%"`` default was
    being emitted unquoted as ``unit_of_measurement: %`` and
    crashing the downstream ``esphome`` load (``%`` is a YAML
    indicator character reserved for directives).
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"v": value})
    assert f'  v: "{value}"' in out


@pytest.mark.parametrize("name", ["api_key", "mqtt.broker", "guest-wifi_2"], ids=str)
def test_generate_component_yaml_emits_secret_reference_unquoted(name: str) -> None:
    """A strict ``!secret <name>`` value emits as a tag, not a quoted literal."""
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"password": f"!secret {name}"})
    assert f"  password: !secret {name}" in out


@pytest.mark.parametrize(
    "value",
    ["!secret foo bar", "!secret a#b", "!secretx", "!secret  double", "!secret "],
    ids=["two-names", "hash-in-name", "no-space", "double-space", "no-name"],
)
def test_generate_component_yaml_quotes_loose_secret_shapes(value: str) -> None:
    """Anything looser than ``!secret <name>`` keeps scalar-safe quoting."""
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"v": value})
    assert f'  v: "{value}"' in out


def test_generate_component_yaml_emits_plain_string_unquoted() -> None:
    """Plain strings render unquoted — the helper only quotes when needed.

    A regression that "just always quotes" produces correct YAML but
    reads nothing like what a human writes by hand and makes diffs
    against pre-existing files unreviewable. Pin the bare-pin case
    (``GPIO4``) so the quoting decision stays selective.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"pin": "GPIO4"})
    assert "  pin: GPIO4" in out
    assert '"GPIO4"' not in out


@pytest.mark.parametrize("value", [42, 3.14])
def test_generate_component_yaml_emits_numeric_value_via_str(value: float) -> None:
    """Numbers render via ``str()`` — ints stay ints, floats keep the dot.

    A regression that quoted numbers (``priority: "0"``) changes the
    YAML type — ESPHome would either reject the cast or accept the
    string and silently re-parse it, depending on the field. Pin
    both shapes so the unquoted-numeric path is locked in.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"v": value})
    assert f"  v: {value}" in out
    assert f'"{value}"' not in out


@pytest.mark.parametrize(
    "value",
    ["100", "-5", "+5", "3.14", "0xFF", "0b101", ".inf", ".nan", "2024-01-01"],
    ids=["int", "neg-int", "pos-int", "float", "hex", "binary", "inf", "nan", "date"],
)
def test_generate_component_yaml_quotes_strings_that_reparse_as_non_string(
    value: str,
) -> None:
    """Strings whose YAML re-parse isn't a string get quoted (issue #901)."""
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"v": value})
    assert f'  v: "{value}"' in out


@pytest.mark.parametrize(
    "value",
    ['"Hello"', "'single'", "with:colon", "has#hash", '"quote\\and\\slash"'],
    ids=[
        "cpp-literal",
        "leading-squote",
        "embedded-colon",
        "embedded-hash",
        "leading-quote-backslash",
    ],
)
def test_generate_component_yaml_quote_bearing_string_round_trips(value: str) -> None:
    r"""Quote/indicator-bearing scalar values survive a full re-parse (#1095).

    A globals ``initial_value`` for a ``std::string`` is a C++ literal
    (``'"Hello"'``); emitting it bare round-trips as plain ``Hello`` so
    ESPHome compiles an undeclared symbol. Embedded ``"`` / ``\`` are
    escaped via ``_quote`` rather than wrapped in invalid ``""..."``.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"v": value})
    assert yaml.safe_load(out)["myc"]["v"] == value


# ---------------------------------------------------------------------------
# generate_component_yaml — nested fields (_emit_field branches)
# ---------------------------------------------------------------------------


def test_generate_component_yaml_emits_nested_dict_as_indented_mapping() -> None:
    """A dict value renders as ``key:`` plus deeper-indented entries.

    The frontend submits the structure of a NESTED config-entry as a
    dict (e.g. ``scan_parameters: {duration: 90s, active: true}``).
    Pin that the helper recurses with deeper block-style indent
    rather than emitting flow style ``{...}`` — ESPHome accepts
    both, but every other tool in the codebase emits block style and
    flow would diff badly against a hand-written file.
    """
    component = _component(component_id="esp32_ble_tracker", category=ComponentCategory.MISC)
    out = generate_component_yaml(
        component,
        {"scan_parameters": {"duration": "90s", "active": True}},
    )
    assert "  scan_parameters:\n" in out
    assert "    duration: 90s" in out
    assert "    active: true" in out


def test_generate_component_yaml_recurses_through_nested_dict_indent() -> None:
    """Two-deep nesting indents twice — recursion keeps the spacing right.

    ``_emit_field`` calls itself with ``indent + "  "`` per level.
    A regression that hardcoded the indent would land second-level
    keys under the wrong parent and ESPHome would reject the file
    with a confusing column-mismatch error.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"outer": {"inner": {"leaf": "v"}}})
    assert "  outer:\n" in out
    assert "    inner:\n" in out
    assert "      leaf: v" in out


def test_generate_component_yaml_handles_mixed_dict_and_scalar_list_without_raising() -> None:
    """
    A list with a leading dict but a non-dict later element falls through.

    The list-of-dicts branch is gated on every element being a dict;
    a mixed list takes the flow-style fallback instead. Without
    the all-dict gate the second-iteration ``item.items()`` call
    would raise ``AttributeError`` and surface as a generic
    internal error to the user. Pin both the no-raise contract
    and the flow-style fallback shape (valid YAML by accident —
    the dict renders as a flow mapping via ``str(dict)`` and the
    scalar renders bare).
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"items": [{"a": 1}, "loose"]})
    assert "items: [{'a': 1}, loose]" in out


def test_generate_component_yaml_emits_list_of_dicts_as_block_sequence() -> None:
    """A list of dicts renders as ``- mapping`` block-sequence items.

    Used for fields whose value is an array of structured entries
    (e.g. ``on_...:`` automations, ``triggers:`` lists). Each item
    gets a ``-`` prefix on its first key, and continuation keys
    indent under it. Pin all four lines (two items, two keys each)
    so a regression that emits the second item without a fresh
    ``-`` prefix — collapsing the sequence into a single mapping —
    shows up here.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(
        component,
        {"items": [{"a": 1, "b": "x"}, {"a": 2, "b": "y"}]},
    )
    assert "  items:\n" in out
    assert "    - a: 1" in out
    assert "      b: x" in out
    assert "    - a: 2" in out
    assert "      b: y" in out


def test_generate_component_yaml_recurses_nested_values_in_list_items() -> None:
    """A mapping or list nested inside a ``- mapping`` item emits as block YAML.

    Pins the mdns ``services[].txt`` shape: the nested dict used to fall
    through ``_format_yaml_value`` as a Python-repr flow map that the
    structured editor could not read back.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(
        component,
        {"services": [{"service": "_zwave", "txt": {"protocol": "esphome"}, "ports": [1, 2]}]},
    )
    assert "      txt:\n        protocol: esphome" in out
    assert "      ports: [1, 2]" in out
    assert "{'" not in out
    assert yaml.safe_load(out)["myc"]["services"] == [
        {"service": "_zwave", "txt": {"protocol": "esphome"}, "ports": [1, 2]}
    ]


@pytest.mark.parametrize("key", ["on", "off", "yes", "no", "true", "false", "null"])
def test_generate_component_yaml_quotes_reserved_word_map_keys(key: str) -> None:
    """A user-typed map key that is a YAML 1.1 keyword round-trips as a string.

    Map keys (``script.parameters``, ``api.variables``, ``mdns.txt``, …)
    come straight from the frontend. Emitted bare, a key like ``on``
    re-parses as the boolean ``True`` — ESPHome silently renames the
    entry and the user's reference no longer resolves.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"parameters": {key: "bool"}})
    assert yaml.safe_load(out)["myc"]["parameters"] == {key: "bool"}


@pytest.mark.parametrize(
    "key",
    ["", "a: b", "#x", "with space "],
    ids=["empty", "colon", "hash", "trailing-space"],
)
def test_generate_component_yaml_quotes_special_char_map_keys(key: str) -> None:
    """Map keys with YAML indicators emit valid YAML that preserves the key.

    An empty key (an unfilled editor row) or one carrying ``:`` / `` #``
    is emitted bare as ``: bool`` / ``a: b: bool`` / ``#x: bool`` — invalid
    YAML or a dropped comment line that the next compile rejects.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"parameters": {key: "bool"}})
    assert yaml.safe_load(out)["myc"]["parameters"] == {key: "bool"}


def test_generate_component_yaml_quotes_reserved_word_keys_in_list_of_dicts() -> None:
    """Inner keys of a ``- mapping`` block-sequence item are quoted too."""
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"items": [{"on": "x"}]})
    assert yaml.safe_load(out)["myc"]["items"] == [{"on": "x"}]


def test_generate_component_yaml_emits_list_of_strings_as_flow_style() -> None:
    """A list of strings renders as ``[a, b]`` flow-style, not Python repr."""
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"modes": ["heat", "cool"]})
    assert "  modes: [heat, cool]" in out


def test_generate_component_yaml_emits_list_of_booleans_lowercased() -> None:
    """
    A list of booleans renders as ``[true, false]``.

    Python ``True`` / ``False`` would be invalid YAML; the flow-style
    branch routes each element through ``_format_yaml_value`` so the
    bool→``true`` / ``false`` lowering applies inside the brackets too.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"levels": [True, False]})
    assert "  levels: [true, false]" in out


def test_generate_component_yaml_emits_list_of_ints_as_flow_style() -> None:
    """A list of ints renders as ``[1, 2, 3]`` flow-style."""
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"ids": [1, 2, 3]})
    assert "  ids: [1, 2, 3]" in out


def test_generate_component_yaml_quotes_flow_string_with_flow_indicator() -> None:
    """
    Strings carrying ``,`` / ``[`` / ``]`` / ``{`` / ``}`` get quoted inside a flow list.

    In flow context those characters are syntactically significant —
    an unquoted ``a,b`` would round-trip as two items rather than one
    string. Pin the quoting so a list whose element contains a comma
    stays one element on parse.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"items": ["a,b", "c"]})
    assert '  items: ["a,b", c]' in out


@pytest.mark.parametrize(
    "value",
    ['a,"b', "x,\\y", '{a},"q"'],
    ids=["embedded-quote", "backslash", "brace-quote"],
)
def test_generate_component_yaml_flow_list_escapes_quote_bearing_element(value: str) -> None:
    """A flow-list element carrying both a flow indicator and a quote/backslash escapes cleanly."""
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"items": [value, "c"]})
    assert yaml.safe_load(out)["myc"]["items"] == [value, "c"]


# ---------------------------------------------------------------------------
# generate_component_yaml — MAP fields with string value templates
# ---------------------------------------------------------------------------


def _component_with_string_map(key: str) -> ComponentCatalogEntry:
    """Component with one MAP entry whose value template is STRING."""
    return ComponentCatalogEntry(
        id="myc",
        name="myc",
        description="",
        category=ComponentCategory.MISC,
        config_entries=[
            ConfigEntry(
                key=key,
                type=ConfigEntryType.MAP,
                label="Map",
                config_entries=[
                    ConfigEntry(key="value", type=ConfigEntryType.STRING, label="Value"),
                ],
            ),
        ],
    )


def test_generate_component_yaml_quotes_map_string_value_that_looks_numeric() -> None:
    """A MAP string-typed value sent as ``"100"`` lands quoted (issue #901)."""
    component = _component_with_string_map("sdkconfig_options")
    out = generate_component_yaml(component, {"sdkconfig_options": {"CONFIG_FOO": "100"}})
    assert '    CONFIG_FOO: "100"' in out


def test_generate_component_yaml_coerces_map_numeric_value_to_quoted_string() -> None:
    """A MAP string-typed value sent as JSON number ``100`` lands as ``"100"``."""
    component = _component_with_string_map("sdkconfig_options")
    out = generate_component_yaml(component, {"sdkconfig_options": {"CONFIG_FOO": 100}})
    assert '    CONFIG_FOO: "100"' in out


def test_generate_component_yaml_leaves_plain_map_string_value_unquoted() -> None:
    """A MAP string value that round-trips as itself stays unquoted."""
    component = _component_with_string_map("sdkconfig_options")
    out = generate_component_yaml(component, {"sdkconfig_options": {"CONFIG_FOO": "y"}})
    assert "    CONFIG_FOO: y" in out
    assert '"y"' not in out


def test_generate_component_yaml_coerce_skips_non_map_entry() -> None:
    """Non-MAP entries pass through the coerce step untouched."""
    component = ComponentCatalogEntry(
        id="myc",
        name="myc",
        description="",
        category=ComponentCategory.MISC,
        config_entries=[
            ConfigEntry(key="label", type=ConfigEntryType.STRING, label="Label"),
        ],
    )
    out = generate_component_yaml(component, {"label": "kitchen"})
    assert "  label: kitchen" in out


def test_generate_component_yaml_coerce_skips_map_without_value_template() -> None:
    """A MAP entry without an inner ``config_entries[0]`` is left alone."""
    component = ComponentCatalogEntry(
        id="myc",
        name="myc",
        description="",
        category=ComponentCategory.MISC,
        config_entries=[
            ConfigEntry(key="opts", type=ConfigEntryType.MAP, label="Opts"),
        ],
    )
    out = generate_component_yaml(component, {"opts": {"k": 1}})
    assert "    k: 1" in out


def test_generate_component_yaml_coerce_skips_map_with_non_string_template() -> None:
    """A MAP whose value template is INTEGER preserves the int value."""
    component = ComponentCatalogEntry(
        id="myc",
        name="myc",
        description="",
        category=ComponentCategory.MISC,
        config_entries=[
            ConfigEntry(
                key="opts",
                type=ConfigEntryType.MAP,
                label="Opts",
                config_entries=[
                    ConfigEntry(key="value", type=ConfigEntryType.INTEGER, label="Value"),
                ],
            ),
        ],
    )
    out = generate_component_yaml(component, {"opts": {"k": 7}})
    assert "    k: 7" in out
    assert '"7"' not in out


def test_generate_component_yaml_coerce_skips_map_value_that_isnt_a_dict() -> None:
    """A MAP field whose value is None emits as ``null`` (coerce no-ops)."""
    component = _component_with_string_map("sdkconfig_options")
    # ``None`` would land here when the frontend submits the field
    # with an empty payload; the coerce step must not blow up and the
    # emitter renders YAML ``null`` rather than Python's ``None``.
    out = generate_component_yaml(component, {"sdkconfig_options": None})
    assert "  sdkconfig_options: null" in out


@pytest.mark.parametrize(
    ("py_value", "expected"),
    [(True, '"true"'), (False, '"false"'), (None, '"null"')],
    ids=["bool-true", "bool-false", "none"],
)
def test_generate_component_yaml_quotes_map_bool_and_none_values(
    py_value: Any, expected: str
) -> None:
    """A MAP string-typed value sent as JSON ``true`` / ``false`` / ``null``.

    Coerce canonicalises to the lowercase YAML keyword, which the
    emitter then quotes — so the round-tripped value stays a string
    rather than landing as a YAML bool / null and tripping
    ``cv.string_strict`` (same class of bug as #901, raised in PR
    review).
    """
    component = _component_with_string_map("sdkconfig_options")
    out = generate_component_yaml(component, {"sdkconfig_options": {"K": py_value}})
    assert f"    K: {expected}" in out


@pytest.mark.parametrize("variant", ["True", "TRUE", "False", "FALSE", "Null", "NULL"])
def test_generate_component_yaml_quotes_case_variant_keyword_strings(variant: str) -> None:
    """``"True"`` / ``"FALSE"`` etc. round-trip as bool/null on YAML 1.1.

    The base allowlist only carried the lowercase forms; PyYAML
    recognises every case variant the spec lists, so a Python string
    ``"True"`` (e.g. ``str(True)``) re-parsed to ``True``. Quote any
    case variant so the value survives as a string.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"v": variant})
    assert f'  v: "{variant}"' in out


def test_generate_component_yaml_quotes_digit_led_control_char_string() -> None:
    r"""A digit-led control-char value (``"0\t"``) is quoted and round-trips.

    Emitted bare it is invalid YAML; the renderer quotes and escapes
    it so a re-parse recovers the exact value.
    """
    component = _component(component_id="myc", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"v": "0\t"})
    assert yaml.safe_load(out)["myc"]["v"] == "0\t"


# ---------------------------------------------------------------------------
# _splice_into_domain_block — defensive guards
# ---------------------------------------------------------------------------


def test_splice_rejects_block_without_matching_domain_header() -> None:
    """A block whose first line isn't ``<domain>:`` returns ``None``.

    The guard exists because ``merge_component_yaml`` could grow a
    code path that hands ``_splice_into_domain_block`` a block built
    for a different domain (e.g. category drift between catalog
    sync and the helper). Pin the rejection so the splice always
    falls through to ``_append_block`` instead of welding the wrong
    list under the wrong header.
    """
    assert _splice_into_domain_block("sensor:\n  - platform: dht\n", "switch", "logger:\n") is None


def test_splice_rejects_new_block_with_no_body() -> None:
    r"""A *new_block* that's just a header (one line, no list item) returns ``None``.

    The guard fires on ``len(block_lines) < 2`` — the splice
    needs at least one body line below the header to insert.
    Defensive against a future caller that constructs a
    block via ``"\n".join([header])`` and forgets the body;
    pin the early-return so a header-without-item splice can't
    silently corrupt the file by appending a bare ``sensor:`` to
    an existing block that already has one.
    """
    existing = "sensor:\n  - platform: dht\n"
    # ``new_block`` is just the header — exactly one line after
    # ``splitlines()``, which is the precondition for the guard.
    assert _splice_into_domain_block(existing, "sensor", "sensor:") is None


def test_splice_appends_newline_when_existing_lacks_trailing_lf() -> None:
    r"""When the existing YAML has no trailing newline, the splice adds one.

    Hand-edited YAMLs occasionally arrive without a final newline
    (some editors strip it). Without the guard, the splice would
    concatenate the new list item directly onto the previous line
    (``    address: 0x76  - platform: dht``), producing invalid
    YAML. Pin the inserted ``\n`` so the new item always lands on
    its own line.
    """
    existing = "sensor:\n  - platform: bme280\n    address: 0x76"  # no trailing newline
    out = _splice_into_domain_block(
        existing, "sensor", "sensor:\n  - platform: dht\n    pin: GPIO4"
    )
    assert out is not None
    assert "    address: 0x76\n" in out
    assert "  - platform: dht\n" in out


# ---------------------------------------------------------------------------
# _generate_id — empty-slug fallback (driven via generate_component_yaml)
# ---------------------------------------------------------------------------


def test_generate_component_yaml_id_falls_back_when_name_slug_is_empty() -> None:
    """A name made entirely of punctuation slugifies to ``""`` → bare component id.

    The slug regex collapses every non-``[a-z0-9]`` run to ``_`` then
    strips outer underscores; a name like ``":::"`` collapses to
    nothing. Without the fallback, the emitted id would be
    ``<comp>_`` (trailing underscore) — invalid as a YAML id and
    rejected by ESPHome at compile time. Pin the bare-component-id
    return so the helper degrades gracefully on punctuation-only
    names.
    """
    component = _component(component_id="hlw8012", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"id": "", "name": ":::"})
    # Auto-filled id is just the component stem — no trailing ``_``.
    assert out.endswith("  id: hlw8012")


def test_generate_component_yaml_id_dedups_leading_chip_stem() -> None:
    """A name already leading with the chip stem doesn't double it in the auto-id."""
    component = _component(component_id="hlw8012", category=ComponentCategory.MISC)
    out = generate_component_yaml(component, {"id": "", "name": "HLW8012 Power Monitor"})
    assert "  id: hlw8012_power_monitor" in out
    assert "hlw8012_hlw8012" not in out


def test_load_yaml_fast_then_esphome_fast_path(tmp_path: Path) -> None:
    """A plain key/value file resolves through the fast loader."""
    path = tmp_path / "secrets.yaml"
    path.write_text("broker: 10.0.0.5\npw: shh\n")
    assert load_yaml_fast_then_esphome(path) == {"broker": "10.0.0.5", "pw": "shh"}


def test_load_yaml_fast_then_esphome_resolves_include_and_merge(tmp_path: Path) -> None:
    """An ``!include`` + merge-key file falls back to ESPHome's loader."""
    (tmp_path / "shared.yaml").write_text("broker: 10.0.0.9\n")
    path = tmp_path / "secrets.yaml"
    path.write_text("<<: !include shared.yaml\npw: shh\n")
    assert load_yaml_fast_then_esphome(path) == {"broker": "10.0.0.9", "pw": "shh"}


def test_load_yaml_fast_then_esphome_raises_on_broken_include(tmp_path: Path) -> None:
    """A broken ``!include`` propagates ESPHome's ``EsphomeError``."""
    path = tmp_path / "secrets.yaml"
    path.write_text("<<: !include does_not_exist.yaml\n")
    with pytest.raises(EsphomeError):
        load_yaml_fast_then_esphome(path)


def test_write_user_yaml_wraps_oserror_as_esphome_error(tmp_path: Path) -> None:
    """A failed write surfaces as ``EsphomeError``, matching ``esphome.helpers.write_file``."""
    with pytest.raises(EsphomeError, match="Could not write file"):
        write_user_yaml(tmp_path / "missing" / "x.yaml", "a: 1\n")


def _cbe(text: str, start: int, indent: str) -> int:
    lines = text.splitlines(keepends=True)
    return child_block_end(lines, start, len(lines), indent)


def test_child_block_end_flush_dash_continues_the_block() -> None:
    text = "api:\n  actions:\n  - action: a\n    then: []\n  encryption:\n    key: k\n"
    assert _cbe(text, 1, "  ") == 4


def test_child_block_end_lone_dash_continues_the_block() -> None:
    text = "api:\n  actions:\n  -\n    action: a\n  encryption:\n    key: k\n"
    assert _cbe(text, 1, "  ") == 4


def test_child_block_end_comment_inside_does_not_end_the_block() -> None:
    text = "api:\n  actions:\n  - action: a\n  # note\n  - action: b\n  encryption:\n    key: k\n"
    assert _cbe(text, 1, "  ") == 5


def test_child_block_end_trims_shallow_banner_but_keeps_deep_comment() -> None:
    text = "api:\n  actions:\n  - action: a\n    # for a\n\n  # banner\n  encryption:\n    key: k\n"
    # The deep ``# for a`` stays inside; the blank + shallow banner trim off.
    assert _cbe(text, 1, "  ") == 4


def test_block_end_index_stops_at_dot_prefixed_key() -> None:
    lines = ["sensor:\n", "  - platform: bme280\n", ".defaultfilters:\n", "  - &throttle\n"]
    assert block_end_index(lines, 0) == 2


def test_block_end_index_skips_column_zero_comments() -> None:
    lines = ["sensor:\n", "  - platform: bme280\n", "# banner\n", "logger:\n"]
    assert block_end_index(lines, 0) == 3


def test_locate_singleton_block_ends_at_dot_prefixed_key() -> None:
    lines = ["api:\n", "  reboot_timeout: 0s\n", ".anchors:\n", "  - &throttle\n"]
    span = _locate_singleton_block(lines, "api")
    assert span is not None
    assert span[:2] == (0, 2)


def test_top_level_key_index_matches_find_block_header() -> None:
    lines = [
        "esphome:\n",
        "sensor:  # comment\n",
        "wifi: !secret creds\n",
        "logger:\n",
        '"quoted":\n',
        "a:b:\n",
        "  nested:\n",
        "- dash:\n",
        "script: |\n",
        "  fake:\n",
        "ota :\n",
        "sensor:\n",
        "interval: &shared\n",
    ]
    index = top_level_key_index(lines)
    assert index == {
        "esphome": 0,
        "sensor": 1,
        "logger": 3,
        '"quoted"': 4,
        "a:b": 5,
        "interval": 12,
    }
    for key in (*index, "wifi", "quoted", "a", "nested", "dash", "script", "fake", "ota"):
        assert index.get(key) == find_block_header(lines, key)


def test_split_value_and_comment_treats_a_quote_inside_a_plain_scalar_as_literal() -> None:
    assert _split_value_and_comment(" bob's  # router note") == (" bob's", "  # router note")
    assert _split_value_and_comment(' "a # b"  # note') == (' "a # b"', "  # note")
    assert _split_value_and_comment(" 'it''s # ok' # c") == (" 'it''s # ok'", " # c")
    # A tag or anchor before the scalar doesn't hide its opening quote.
    assert _split_value_and_comment(' !secret "my # pass" # c') == (' !secret "my # pass"', " # c")
    assert _split_value_and_comment(" &a 'x # y'  # c") == (" &a 'x # y'", "  # c")
    assert _split_value_and_comment(" !secret pw  # c") == (" !secret pw", "  # c")


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        pytest.param("id: 'my_id'", "my_id", id="single_quoted"),
        pytest.param('  - id: "my_id"', "my_id", id="double_quoted_list_item"),
        pytest.param("id: my_id  # note", "my_id", id="trailing_comment"),
    ],
)
def test_line_defined_id_strips_quotes_and_comments(line: str, expected: str) -> None:
    """Quoted or comment-trailing id values resolve to the bare identifier."""
    assert _line_defined_id(line) == expected

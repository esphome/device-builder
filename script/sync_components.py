#!/usr/bin/env python3
"""Generate the split component catalog from ESPHome's pre-built schema bundle.

Emits ``definitions/components.index.json`` plus per-id body files
under ``definitions/components/<id>.json``.

The schema repo (https://github.com/esphome/esphome-schema) publishes a
schema.zip per ESPHome release containing one JSON file per component.
That bundle drives VS Code's ESPHome extension and the official Builder
editor — it's the authoritative description of what each component
accepts in YAML. We use it as the primary source of structure, types,
defaults, and field descriptions.

A small amount of ESPHome introspection still happens for things the
schema doesn't capture:

- ``platform_defaults`` (``cv.SplitDefault`` per-target-platform values
  used by the backend to filter inapplicable fields)
- ``multi_conf`` (whether a component can be added more than once)
- ``supported_platforms`` (which target chips the component runs on)

Image URLs come from the docs repo's index page (the only MDX scraping
that survives the rewrite).

Usage
-----

    python script/sync_components.py                # latest stable release
    python script/sync_components.py --version 2026.4.3
    python script/sync_components.py --include-prereleases
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import copy
import importlib
import inspect
import json
import logging
import os
import re
import shutil
import sys
import textwrap
import time
import unicodedata
import urllib.request
import zipfile
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cache
from io import BytesIO
from pathlib import Path
from types import CodeType, FunctionType, SimpleNamespace
from typing import Any, Literal, NamedTuple

import orjson
import voluptuous as vol

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_LOGGER = logging.getLogger("sync_components")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_DEFINITIONS_DIR = _REPO_ROOT / "esphome_device_builder" / "definitions"
_OUTPUT_INDEX_FILE = _DEFINITIONS_DIR / "components.index.json"
_OUTPUT_BODIES_DIR = _DEFINITIONS_DIR / "components"
_AUTOMATIONS_INDEX_FILE = _DEFINITIONS_DIR / "automations.index.json"
_AUTOMATIONS_BODIES_DIR = _DEFINITIONS_DIR / "automations"
_PIN_REGISTRY_MODES_INDEX_FILE = _DEFINITIONS_DIR / "pin_registry_modes.index.json"
_PLATFORM_CAPABILITIES_INDEX_FILE = _DEFINITIONS_DIR / "platform_capabilities.index.json"
_MIGRATION_RULES_INDEX_FILE = _DEFINITIONS_DIR / "migration_rules.index.json"
_CACHE_ROOT = _REPO_ROOT / ".cache"

# Fields stripped from index entries — they belong on the per-id body
# files only. Slim-index keeps the catalog UI's list / search /
# filter paths off the per-field tree. ``bus_constraints`` stays in the
# index: bus availability checks need every configured component's
# claims without hydrating bodies.
_INDEX_DROP_FIELDS: frozenset[str] = frozenset({"config_entries", "required_groups"})

# Actions with more top-level config entries than this are flagged
# form_editable=False (LVGL *.update sits at 160+, every other action <= 30).
_MAX_FORM_CONFIG_ENTRIES = 80

_RELEASES_API = "https://api.github.com/repos/esphome/esphome-schema/releases"
_SCHEMA_URL_TEMPLATE = "https://schema.esphome.io/{version}/schema.zip"
_DOCS_INDEX_URL = (
    "https://raw.githubusercontent.com/esphome/esphome.io/current/"
    "src/content/docs/components/index.mdx"
)
_DOCS_REPO_URL = "https://github.com/esphome/esphome.io.git"
_DOCS_REPO_BRANCH = "current"
_DOCS_CLONE_DIR = "esphome.io"
_DOCS_INDEX_CACHE_NAME = "esphome.io-index.mdx"
# The docs index is a moving target (new components land weekly), unlike
# the version-keyed schema bundles which cache immutably.
_DOCS_INDEX_MAX_AGE = 24 * 3600.0
_IMAGE_BASE_URL = "https://esphome.io/images/"
# A ``badge:<Name>`` docs-index image is an SVG the site generates at
# ``images/badges/<name>.svg`` (esphome.io's src/lib/badges.mjs).
_DOCS_BADGE_IMAGE_PREFIX = "badge:"
_DOCS_BADGE_IMAGE_DIR = "badges/"

# CDN at schema.esphome.io rejects requests without a recognisable
# User-Agent. Use the project name + repo URL so any traffic is easy
# for the ESPHome team to identify.
_USER_AGENT = "esphome-device-builder-backend (https://github.com/esphome/device-builder-dashboard)"

# Re-import the runtime catalog's internal-helper denylist so the
# generator and the runtime loader share one source of truth — see
# ``controllers/components.py`` for the rationale (issue #325).
sys.path.insert(0, str(_REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _board_mcus import board_mcus, nrf52_board_variants, nrf52_variants  # noqa: E402
from _catalog_split import (  # noqa: E402
    emit_body_with_roundtrip,
    prepare_next_bodies_dir,
    swap_split_catalog_in,
)
from _esphome_version import assert_installed_esphome  # noqa: E402
from _repo_cache import ensure_shallow_git_repo  # noqa: E402

from esphome_device_builder.controllers.components import (  # noqa: E402
    INTERNAL_COMPONENT_IDS as _INTERNAL_COMPONENT_IDS,
)
from esphome_device_builder.controllers.components import variant_to_key  # noqa: E402
from esphome_device_builder.helpers.automation_keys import (  # noqa: E402
    BRANCH_ACTIONS_KEY as _BRANCH_ACTIONS_KEY,
)
from esphome_device_builder.helpers.automation_keys import (  # noqa: E402
    BRANCH_CONDITION_KEY as _BRANCH_CONDITION_KEY,
)
from esphome_device_builder.helpers.automation_keys import (  # noqa: E402
    CONDITION_GATE_KEYS as _CONDITION_GATE_KEYS,
)
from esphome_device_builder.helpers.automation_keys import (  # noqa: E402
    bare_trigger_key,
    is_trigger_key,
)
from esphome_device_builder.helpers.chips import normalize_chip_variant  # noqa: E402
from esphome_device_builder.helpers.version_compat import release_line_reached  # noqa: E402
from esphome_device_builder.migration_rule_kinds import (  # noqa: E402
    MIGRATION_RULE_EXTRA_FIELDS,
)
from esphome_device_builder.models import (  # noqa: E402
    RP2_ALIAS_PLATFORM,
    RP2_CANONICAL_PLATFORM,
    AutomationAction,
    AutomationActionIndex,
    AutomationCondition,
    AutomationConditionIndex,
    AutomationTrigger,
    AutomationTriggerIndex,
    ComponentCatalogEntry,
    ComponentCategory,
    Filter,
    FilterIndex,
    LightEffect,
    LightEffectIndex,
    PinFeature,
    PinMode,
    Platform,
    normalize_platform,
)
from script._light_schemas import (  # noqa: E402
    resolve_light_effects_applies_to,
)


def _domains_from_ids(component_ids: Iterable[str]) -> frozenset[str]:
    """Platform domains among *component_ids* — the ``<domain>.<stem>`` dotted-id prefixes."""
    return frozenset(cid.split(".", 1)[0] for cid in component_ids if "." in cid)


def _platform_domains_from_shipped_index() -> frozenset[str]:
    """Platform domains present in the checked-in catalog."""
    payload = orjson.loads(_OUTPUT_INDEX_FILE.read_bytes())
    return _domains_from_ids(c["id"] for c in payload["components"])


# Top-level platform domains in the schema. Components are keyed as
# ``<id>.<domain>`` in the schema files — e.g. ``dht.sensor`` lives in
# dht.json under the key ``dht.sensor``. Seeded from the shipped catalog
# so importing the module needs no schema bundle; ``load_index``
# refreshes it from the fresh bundle.
_PLATFORM_DOMAINS: frozenset[str] = _platform_domains_from_shipped_index()

# Top-level components whose ``CONFIG_SCHEMA`` is a ``cv.ensure_list`` (a list of
# instances) but which don't set the component-registry ``MULTI_CONF`` flag, so
# introspection reports them single-instance. ``spi`` is the case that bit us: a
# board needing two SPI buses (a display bus + a separate touch bus) had its second
# ``spi:`` silently dropped by the merge, which only splices a repeated top-level
# block for ``multi_conf`` components. ``i2c``/``uart`` set ``MULTI_CONF`` upstream
# and don't need this. Stamp it here so ``spi`` behaves identically to them —
# including the reference-advanced pass that reads ``multi_conf`` — rather than
# post-hoc.
_LIST_SCHEMA_MULTI_CONF: frozenset[str] = frozenset({"spi"})

# Plain top-level keys we don't want to surface as user-facing components.
# ``core`` is the indexing-only metadata block in esphome.json.
_HIDDEN_TOP_LEVEL: frozenset[str] = frozenset({"core"})

# Synthetic umbrella entries for legacy bare-key domains. Both ``ota:``
# and ``time:`` accept a legacy bare-mapping form that predates the
# platform-based shape — bare ``ota:`` implicitly uses the ``esphome``
# OTA platform, bare ``time:`` implicitly uses ``homeassistant``. The
# catalog only ships qualified ``<domain>.<platform>`` entries, so a
# ``get_component("ota")`` lookup or an ``ota`` value in
# ``loaded_integrations`` previously had no exact-id hit. The
# umbrella entries fill that gap with a description that names the
# implicit default platform and lists the platforms available today.
#
# The injector iterates the freshly-built catalog at sync time so
# the platform list in the description stays accurate as platforms
# come and go upstream.
_UMBRELLA_ENTRIES: tuple[dict[str, str], ...] = (
    {
        "id": "ota",
        "name": "OTA Updates",
        "category": "ota",
        "default_platform": "esphome",
        "summary": "Over-the-Air firmware updates",
        "docs_url": "https://esphome.io/components/ota/",
    },
    {
        "id": "time",
        "name": "Time Source",
        "category": "time",
        "default_platform": "homeassistant",
        "summary": "Time source / real-time clock for the device",
        "docs_url": "https://esphome.io/components/time/",
    },
)

# Map prebuilt-schema ``type`` strings to our ConfigEntryType enum.
# Things not in this table fall through to STRING.
_TYPE_MAP: dict[str, str] = {
    "boolean": "boolean",
    "integer": "integer",
    "string": "string",
    "enum": "string",  # SELECT-style; the underlying value is a string
    "pin": "pin",
    "schema": "nested",
    "trigger": "nested",
    "use_id": "id",
}

# ``data_type`` strings narrow the integer range or pick a different
# concrete type. Subset that maps cleanly onto our enum.
_DATA_TYPE_PRIMITIVE: dict[str, str] = {
    "positive_int": "integer",
    "positive_not_null_int": "integer",
    "uint8_t": "integer",
    "uint16_t": "integer",
    "uint32_t": "integer",
    "hex_uint8_t": "integer",
    "hex_uint16_t": "integer",
    "hex_uint32_t": "integer",
    "hex_uint64_t": "integer",
    "positive_float": "float",
    "port": "integer",
}

# Numeric bounds inferred from ``data_type``.
_DATA_TYPE_RANGE: dict[str, tuple[int, int]] = {
    "uint8_t": (0, 255),
    "hex_uint8_t": (0, 255),
    "uint16_t": (0, 65535),
    "hex_uint16_t": (0, 65535),
    "uint32_t": (0, 4294967295),
    "hex_uint32_t": (0, 4294967295),
    "port": (0, 65535),
}

# ``data_type`` strings that signal "this integer should display
# as hexadecimal". Mirrors ESPHome's ``cv.hex_uint*_t`` family
# (and by extension ``cv.i2c_address``, which is just the 8-bit
# variant under a friendlier name). The frontend reads
# ``display_format == "hex"`` to render values as ``0x76`` and
# accept both ``0x76`` and ``118`` on entry — the round-trip
# YAML pretty-prints with hex literals so the file stays
# readable for the hardware-conventional notation.
_DATA_TYPE_HEX: frozenset[str] = frozenset(
    {
        "hex_uint8_t",
        "hex_uint16_t",
        "hex_uint32_t",
        "hex_uint64_t",
    }
)

# ``use_id_type`` is shaped ``"[esphome::]<namespace>::<ClassName>"``. Map the
# namespace to the catalog's component domain. ``switch_`` has a
# trailing underscore (the C++ namespace can't be ``switch``); we strip
# it. Everything else is identity.
_USE_ID_NAMESPACE_OVERRIDES: dict[str, str] = {
    "switch_": "switch",
    "binary_sensor": "binary_sensor",
    "text_sensor": "text_sensor",
}

# Fields whose key appears in this set get auto-detected as a secret
# value (renders masked in the form). Same heuristic as the previous
# sync — schema doesn't tag these explicitly.
_SECRET_KEY_FRAGMENTS = ("password", "passcode", "secret", "token", "api_key", "apikey")

# Schema-time keys we don't expose to the user (build-system / preload).
# ``mqtt_id`` / ``zigbee_id`` are auto-``GenerateID``'d internal refs.
# Do not add ``web_server_base_id``: singleton auto-loaded base ids
# stay in the catalog as advanced pickers (#1441).
_SKIP_KEYS: frozenset[str] = frozenset({"mqtt_id", "zigbee_id", "then"})

# Per-component fields that the catalog should not expose.
# Keyed by ``(component_id, field_key)``.
#
# - ``esp32.board`` / ``rp2.board``: these platforms carry a
#   ``variant`` that the user selects instead (schema enforces
#   ``has_at_least_one_key(board, variant)``), so the editor surfaces
#   ``variant`` and the board itself comes from the board catalog. The
#   variant-less platforms (esp8266, nrf52, bk72xx, rtl87xx, ln882x)
#   have ``board`` as their required sole selector and surface it as a
#   board combobox — see ``_BOARD_COMBOBOX_PLATFORMS``.
_SKIP_COMPONENT_FIELDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("esp32", "board"),
        (RP2_CANONICAL_PLATFORM, "board"),
        # The schema bundle conflates microphone.MICROPHONE_SCHEMA with
        # the microphone source schema used by consumers of a microphone.
        ("microphone.i2s_audio", "microphone"),
    }
)

# Platform components whose ``board`` is the required, sole selector
# (no ``variant``). Their ``board`` entry is surfaced as a combobox of
# the platform's catalog boards plus free-text — see
# ``_apply_board_options``.
_BOARD_COMBOBOX_PLATFORMS: frozenset[str] = frozenset(
    {"esp8266", "nrf52", "bk72xx", "rtl87xx", "ln882x"}
)

# UART ``DEBUG_SCHEMA`` shape — shared between ``uart.debug`` (the
# original) and ``ble_nus.debug`` (which imports ``maybe_empty_debug``
# from uart and reuses the same schema). Defined once here so both
# overrides stay in lockstep when DEBUG_SCHEMA grows a field upstream.
_UART_DEBUG_OVERRIDE: dict[str, Any] = {
    "type": "nested",
    "label": "Debug",
    "description": (
        "Log UART traffic to the ESPHome log for troubleshooting. "
        "Bare `debug:` enables hex logging with sensible defaults."
    ),
    "advanced": False,
    "help_link": "https://esphome.io/components/uart#debugging",
    "config_entries": [
        {
            "key": "direction",
            "type": "string",
            "label": "Direction",
            "description": "Which side of the bus to log. Defaults to `BOTH`.",
            "default_value": "BOTH",
            "options": [
                {"label": "BOTH", "value": "BOTH"},
                {"label": "RX", "value": "RX"},
                {"label": "TX", "value": "TX"},
            ],
            "help_link": "https://esphome.io/components/uart#debugging",
        },
        {
            "key": "debug_prefix",
            "type": "string",
            "label": "Debug Prefix",
            "description": (
                "Prefix prepended to every debug log line. Useful "
                "when multiple UART buses log at the same time."
            ),
            "default_value": "",
            "help_link": "https://esphome.io/components/uart#debugging",
        },
        {
            "key": "dummy_receiver",
            "type": "boolean",
            "label": "Dummy Receiver",
            "description": (
                "Capture incoming bytes even when no UART device "
                "component is bound to the bus. Defaults to `false`."
            ),
            "default_value": False,
            "advanced": True,
            "help_link": "https://esphome.io/components/uart#debugging",
        },
        {
            "key": "after",
            "type": "nested",
            "label": "After",
            "description": "When to flush accumulated bytes to the log.",
            "advanced": True,
            "help_link": "https://esphome.io/components/uart#debugging",
            "config_entries": [
                {
                    "key": "bytes",
                    "type": "integer",
                    "label": "Bytes",
                    "description": (
                        "Flush after this many bytes have been accumulated. Defaults to 150."
                    ),
                    "default_value": 150,
                    "help_link": "https://esphome.io/components/uart#debugging",
                },
                {
                    "key": "timeout",
                    "type": "time_period",
                    "label": "Timeout",
                    "description": (
                        "Flush after no bytes have been seen for this long. Defaults to `100ms`."
                    ),
                    "default_value": "100ms",
                    "help_link": "https://esphome.io/components/uart#debugging",
                },
                {
                    "key": "delimiter",
                    "type": "string",
                    "label": "Delimiter",
                    "description": ("Flush as soon as this byte sequence is seen in the stream."),
                    "help_link": "https://esphome.io/components/uart#debugging",
                },
            ],
        },
    ],
}


# LEGACY — DO NOT EXTEND unless there is genuinely no other option.
#
# Per-(component, field) overrides that hand-author the ConfigEntry the
# prebuilt schema fails to model: a custom ESPHome validator erases the
# inner schema upstream, so the bundle emits a bare string / opaque dict
# and we patch the real shape back in here. Each value is a partial
# ConfigEntry dict merged over the schema-derived one.
#
# Why this is a code smell: the data is hand-maintained and frozen, so
# it drifts from the live schema as ESPHome evolves — the override keeps
# winning even after upstream learns to emit the field correctly, and
# nobody notices until the rendered form is wrong. Every entry is a
# standing maintenance liability, not a feature.
#
# Before adding an entry, exhaust the alternatives: fix the upstream
# schema generator, recover the type in ``_convert_config_vars`` /
# ``_convert_field``, or backfill via ``_backfill_descriptions_from_mdx``.
# Only when none of those can express the field does a new override
# belong here — and then document the exact upstream gap that forces it,
# as the existing entries do.
# Common serial baud rates offered as a combo box for bare ``cv.int_`` baud
# fields the schema can't enumerate. Shared by the ``uart`` and ``logger``
# ``baud_rate`` overrides; ``allow_custom_value`` keeps any other rate typeable.
_BAUD_RATE_OPTIONS: list[dict[str, str]] = [
    {"label": str(rate), "value": str(rate)}
    for rate in (2400, 4800, 9600, 19200, 38400, 57600, 115200, 230400, 256000, 460800, 921600)
]

_FIELD_OVERRIDES: dict[tuple[str, str], dict[str, Any]] = {
    # ``web_server.sorting_groups`` is accepted only with ``version: 3``
    # — enforced upstream by the custom ``validate_sorting_groups``
    # validator, which the schema bundle can't express. Gate on the
    # sibling ``version``; the YAML scalar arrives as an int or a
    # quoted string, so list both shapes.
    ("web_server", "sorting_groups"): {
        "depends_on": "version",
        "depends_on_value_any": [3, "3"],
    },
    # ``api.encryption`` is validated by a custom function in ESPHome
    # so the schema generator emits only ``{key: Optional, docs: ...}``
    # — no inner schema, no type. The actual YAML shape is a small
    # mapping with one optional ``key`` (the pre-shared encryption
    # key). Render as a nested group on the main form so the user can
    # toggle it on and (optionally) supply the key.
    ("api", "encryption"): {
        "type": "nested",
        "advanced": False,
        "config_entries": [
            {
                "key": "key",
                "type": "secure_string",
                "label": "Encryption key",
                "description": (
                    "Pre-shared base64-encoded key for encrypting API traffic. "
                    "Leave empty to let ESPHome generate one — Home Assistant "
                    "will read it back during pairing."
                ),
                "required": False,
                "advanced": False,
                "help_link": ("https://esphome.io/components/api#configuration-variables"),
            },
        ],
    },
    # ``api.actions`` (and its legacy ``services`` alias) is a list of
    # named callable actions owned by the automations UI — the navigator
    # lists them and ``<esphome-api-action-editor>`` edits each one. The
    # generic nested form can't represent the named-list shape and would
    # duplicate that surface, so hide both from the visual form (YAML
    # completion still offers them).
    ("api", "actions"): {"hidden": True},
    ("api", "services"): {"hidden": True},
    # ``wifi.ap`` is wrapped in a custom validator (``wifi_network_ap``)
    # so the schema bundle drops the inner schema and types it as a
    # bare string. The actual YAML shape is a fallback access point
    # — same fields as a network entry plus ``ap_timeout``. Surface it
    # as a nested group on the main form (it's a feature users
    # actively configure for offline recovery, not an advanced knob)
    # and rename the label away from the schema's bare ``Ap``.
    ("wifi", "ap"): {
        "type": "nested",
        "label": "Fallback Access Point",
        "description": (
            "Bring up an access point on the device when it can't reach "
            "the configured WiFi network. Pair with `captive_portal:` "
            "or `web_server:` so the user can connect to the AP and "
            "reconfigure WiFi from a phone."
        ),
        "advanced": False,
        "help_link": "https://esphome.io/components/wifi#access-point-mode",
        "config_entries": [
            {
                "key": "ssid",
                "type": "string",
                "label": "SSID",
                "description": (
                    "Name of the access point to create. Leave empty to use the device name."
                ),
                "help_link": "https://esphome.io/components/wifi#access-point-mode",
            },
            {
                "key": "password",
                "type": "secure_string",
                "label": "Password",
                "description": ("Password for the access point. Leave empty for an open network."),
                "help_link": "https://esphome.io/components/wifi#access-point-mode",
            },
            {
                "key": "channel",
                "type": "integer",
                "label": "Channel",
                "description": ("2.4GHz channel the AP should operate on (1-14). Defaults to 1."),
                "default_value": 1,
                "range": [1, 14],
                "advanced": True,
                "help_link": "https://esphome.io/components/wifi#access-point-mode",
            },
            {
                "key": "ap_timeout",
                "type": "time_period",
                "label": "AP Timeout",
                "description": (
                    "Time without a station connection before the "
                    "fallback access point comes up. Set to `0s` to "
                    "disable automatic startup. Defaults to `90s`."
                ),
                "default_value": "90s",
                "advanced": True,
                "help_link": "https://esphome.io/components/wifi#access-point-mode",
            },
            {
                "key": "manual_ip",
                "type": "nested",
                "label": "Manual IP",
                "description": (
                    "Manually set the IP options for the AP. Same "
                    "fields as the station-side `manual_ip:`."
                ),
                "advanced": True,
                "help_link": "https://esphome.io/components/wifi#access-point-mode",
                "config_entries": [
                    {
                        "key": "static_ip",
                        "type": "string",
                        "label": "Static IP",
                        "description": "The static IP of the AP.",
                        "required": True,
                        "help_link": "https://esphome.io/components/wifi#access-point-mode",
                    },
                    {
                        "key": "gateway",
                        "type": "string",
                        "label": "Gateway",
                        "description": "The gateway of the AP network.",
                        "required": True,
                        "help_link": "https://esphome.io/components/wifi#access-point-mode",
                    },
                    {
                        "key": "subnet",
                        "type": "string",
                        "label": "Subnet",
                        "description": "The subnet of the AP network.",
                        "required": True,
                        "help_link": "https://esphome.io/components/wifi#access-point-mode",
                    },
                    {
                        "key": "dns1",
                        "type": "string",
                        "label": "DNS 1",
                        "description": "The main DNS server for the AP.",
                        "default_value": "0.0.0.0",
                        "advanced": True,
                        "help_link": "https://esphome.io/components/wifi#access-point-mode",
                    },
                    {
                        "key": "dns2",
                        "type": "string",
                        "label": "DNS 2",
                        "description": "The backup DNS server for the AP.",
                        "default_value": "0.0.0.0",
                        "advanced": True,
                        "help_link": "https://esphome.io/components/wifi#access-point-mode",
                    },
                ],
            },
        ],
    },
    # ``uart.debug`` is wired through ``maybe_empty_debug`` (a custom
    # validator that accepts a bare ``debug:`` and substitutes ``{}``)
    # which hides ``DEBUG_SCHEMA`` from the bundle. The actual YAML is
    # a mapping with direction / prefix / accumulator settings.
    ("uart", "debug"): _UART_DEBUG_OVERRIDE,
    # ``uart.baud_rate`` is a bare required ``cv.int_`` — the schema offers
    # no hint, so the wizard's "Add" stays disabled until the user knows a
    # rate. Curate the common rates as a combo box (custom entry still
    # allowed) and default to 115200 so a required-field seed enables Add
    # and writes ``baud_rate: 115200``. Stays ``integer``/``required`` so
    # the seed commits the value and bus_constraints can override it.
    ("uart", "baud_rate"): {
        "default_value": 115200,
        "allow_custom_value": True,
        "options": _BAUD_RATE_OPTIONS,
    },
    # ``ble_nus.debug`` reuses ``uart.maybe_empty_debug`` for the same
    # ``DEBUG_SCHEMA``. Mirror the override and just retitle the
    # description so it reads about BLE NUS traffic rather than UART.
    ("ble_nus", "debug"): {
        **_UART_DEBUG_OVERRIDE,
        "description": (
            "Log BLE NUS traffic to the ESPHome log for troubleshooting. "
            "Bare `debug:` enables hex logging with sensible defaults."
        ),
    },
    # ``ethernet.clk`` is ``cv.Optional`` in the schema but a final-validate
    # step requires it for RMII PHYs unless the deprecated ``clk_mode``
    # migrates into it (removal scheduled 2026.9.0). Mark it required on the
    # main form; the variant gate already scopes it to the RMII types.
    ("ethernet", "clk"): {
        "required": True,
        "advanced": False,
    },
    # ``esphome.comment`` is node metadata that only surfaces in the web
    # server UI; keep it off the main form behind the Advanced toggle.
    ("esphome", "comment"): {
        "advanced": True,
    },
    # ``ota.esphome.allow_partition_access``: surface on the main form, esp32-only.
    # Its esp32 rule lives in FINAL_VALIDATE, not a field-level ``cv.only_on``, so
    # ``_collect_platform_constraints`` can't gate it — stamp the platform here or
    # it renders on every OTA platform.
    ("ota.esphome", "allow_partition_access"): {
        "advanced": False,
        "supported_platforms": ["esp32"],
    },
    # ``logger.hardware_uart`` is commonly set (USB_SERIAL_JTAG vs UART0 on
    # newer ESP32 variants); keep it on the main form, not behind Advanced.
    ("logger", "hardware_uart"): {
        "advanced": False,
    },
    # ``web_server.version`` picks the UI flavor (users actively switch 2 → 3,
    # and it gates ``sorting_groups``); keep it on the main form. The generic
    # key stays advanced elsewhere (``ota.esphome.version`` is a compat knob).
    ("web_server", "version"): {
        "advanced": False,
    },
    # ``logger.baud_rate`` is a bare ``cv.int_`` like ``uart.baud_rate``; offer
    # the same combo box plus logger's documented ``0`` (disable UART logging)
    # sentinel. Merge keeps the field Optional/Advanced with its 115200 default.
    ("logger", "baud_rate"): {
        "allow_custom_value": True,
        "options": [{"label": "0 (disable logging)", "value": "0"}, *_BAUD_RATE_OPTIONS],
    },
}

# Field paths whose live ``vol.Range`` max is derived from the machine
# running the sync. ``esphome.compile_process_limit`` is
# ``cv.int_range(min=1, max=get_usable_cpu_count())`` upstream, so the
# walked bound is the sync runner's core count, not the user's compile
# host, and churns between regens on different hardware. The wire
# ``range`` is a closed pair with no min-only form, so these ship fully
# unbounded; upstream validates against the real count at compile time.
# Keyed on the bare introspection id (``stem if domain else top_key``),
# so an entry for a platform stem applies across every domain sharing it.
_MACHINE_DERIVED_RANGE_FIELDS: set[tuple[str, tuple[str, ...]]] = {
    ("esphome", ("compile_process_limit",)),
}

# UART ``bus_constraints`` the schema can't express, filled into the captured
# constraints (captured wins). Keyed by the catalog id whose "+ Add UART" detour
# reads it. A scalar is a fixed rate; a list narrows the detour's baud combo box
# to those choices, default-first. The fixed-baud rows are a stopgap until
# upstream validates each rate and a re-sync captures it; CN105's choice is
# permanent (variable by heat-pump model).
_CURATED_BUS_CONSTRAINTS: dict[str, dict[str, dict[str, Any]]] = {
    "mitsubishi_cn105": {"uart": {"baud_rate": [2400, 9600]}},
    "sensor.bl0940": {"uart": {"baud_rate": 4800}},
    "sensor.pzem004t": {"uart": {"baud_rate": 9600}},
    "sensor.senseair": {"uart": {"baud_rate": 9600}},
    "sensor.sds011": {"uart": {"baud_rate": 9600}},
    "sensor.sm300d2": {"uart": {"baud_rate": 9600}},
    "rdm6300": {"uart": {"baud_rate": 9600}},
    "fingerprint_grow": {"uart": {"baud_rate": 57600}},
    "climate.midea": {"uart": {"baud_rate": 9600}},
    "rf_bridge": {"uart": {"baud_rate": 19200}},
    "light.shelly_dimmer": {"uart": {"baud_rate": 115200}},
    "sim800l": {"uart": {"baud_rate": 9600}},
}

# Base-schema references that mark a field as a *sub-reading* of a
# multi-sensor platform (DHT exposes ``temperature:`` / ``humidity:``;
# debug exposes ``free:`` / ``block:`` / etc). Sub-readings are
# optional by upstream schema, but they're the *reason* a multi-sensor
# platform exists — keeping them on the main form (not hidden under
# "Show advanced settings") is what users expect (#983).
_SUB_READING_BASE_SCHEMAS: frozenset[str] = frozenset(
    {
        "sensor._SENSOR_SCHEMA",
        "binary_sensor._BINARY_SENSOR_SCHEMA",
        "text_sensor._TEXT_SENSOR_SCHEMA",
    }
)

# Map from the ``**type**`` doc prefix marker to our ConfigEntryType.
# The schema docs lead with bracketed type names (``**[Time](...)**:``)
# or bold scalars (``**boolean**:``); we strip the markup and look up
# the resulting key here.
_DOC_PREFIX_TYPES: dict[str, str] = {
    "Time": "time_period",
    "Time Period": "time_period",
    "MAC Address": "mac_address",
    "MAC": "mac_address",
    "Pin": "pin",
    "Color": "color",
    "Lambda": "lambda",
    "Icon": "icon",
    "boolean": "boolean",
    "float": "float",
    "string": "string",
    "int": "integer",
    "Action": "nested",
    "Automation": "nested",
}

# Time-period default values are short strings like ``"60s"``,
# ``"5min"``, ``"1h30s"``. Each segment is a digit run + a fixed
# unit; the repeating group sticks to the same closed unit
# alternation rather than ``\w+`` so the engine can't backtrack
# exponentially on inputs like ``"9s9" + "00" * N`` (CodeQL
# ReDoS alert). The caller pre-strips whitespace so no ``\s*``
# is needed here either.
_TIME_PERIOD_DEFAULT = re.compile(
    r"^\d+(?:\.\d+)?(?:ms|us|ns|min|s|h|d)"
    r"(?:\d+(?:\.\d+)?(?:ms|us|ns|min|s|h|d))*$"
)


class Visibility(StrEnum):
    """Consumer-side mirror of upstream esphome's ``cv.Visibility``.

    Upstream (esphome/esphome#16267, 2026.5.0b1) models the
    schema-author UI hint as a ``StrEnum`` and dumps the string
    form (``"advanced"`` / ``"yaml_only"``) onto each field. The
    key is absent when the author didn't mark the field. Mirror
    that as a ``StrEnum`` here so the consumer compares against
    a typed value rather than bare string literals; the enum
    member's string value is what the dumper emits, so
    ``raw["visibility"] == Visibility.ADVANCED`` works directly.

    Strictness ordering: ``YAML_ONLY`` is strictly stronger than
    ``ADVANCED``, which is strictly stronger than ``UI``
    (esphome/esphome#17503, 2026.7.0b2), the least-hidden rung —
    it pins the field to the main form over the consumer-side
    heuristics, but not over the structural cascade (a field
    inside an advanced parent block stays at-least advanced).
    """

    UI = "ui"
    ADVANCED = "advanced"
    YAML_ONLY = "yaml_only"


# Base entity / framework fields that always render under "Advanced" by
# default — valid but rarely tweaked. Same set as the previous sync.
_ADVANCED_BASE_KEYS: frozenset[str] = frozenset(
    {
        "internal",
        "disabled_by_default",
        "entity_category",
        "state_class",
        "accuracy_decimals",
        "force_update",
        "setup_priority",
        "expire_after",
        "filters",
        "interlock",
        "interlock_wait_time",
        # MQTT entity options
        "qos",
        "retain",
        "discovery",
        "subscribe_qos",
        "state_topic",
        "command_topic",
        "availability",
        # Zigbee entity options
        "zigbee_sensor",
        "zigbee_switch",
        "zigbee_binary_sensor",
        "zigbee_button",
        "zigbee_cover",
        "zigbee_climate",
        "zigbee_fan",
        "zigbee_light",
        "zigbee_lock",
        "zigbee_number",
        "zigbee_select",
        "zigbee_text",
        "zigbee_text_sensor",
    }
)

# Order in which entries appear in the rendered form. The advanced/
# main-form split is decided separately — this just controls relative
# rank within each section.
_IMPORTANT_KEY_ORDER: tuple[str, ...] = (
    # Discriminators first — they decide which other fields render.
    "platform",
    "type",
    "framework",  # esp32 / esp8266 framework selector (arduino vs esp-idf)
    # Identification
    "name",
    "friendly_name",
    "icon",
    # Credentials / connection
    "ssid",
    "password",
    "broker",
    "username",
    "auth",  # web_server's credentials group — its security banner's target
    # Hardware
    "pin",
    "address",
    "i2c_id",
    "spi_id",
    "uart_id",
    # Behaviour
    "device_class",
    "unit_of_measurement",
    "restore_mode",
    "update_interval",
    "model",
    "variant",
    "inverted",
    "level",  # logger.level — most users want to see/pick this
    # Common esphome-block metadata. ``areas`` is deliberately absent:
    # it only pays off with the advanced ``devices`` sub-device grouping,
    # so it belongs under Advanced with it (``area`` alone stays here).
    "area",
    "comment",
    # Important fields that stay flagged advanced — keep their sort
    # priority but render under the "Advanced" section.
    "id",
)
_IMPORTANT_KEYS: frozenset[str] = frozenset(_IMPORTANT_KEY_ORDER)
# Subset of important keys that stay flagged advanced (id keeps its
# sort priority but always lives under the advanced section).
_ADVANCED_IMPORTANT_KEYS: frozenset[str] = frozenset({"id"})
# Important keys that move under the advanced section when the platform
# pre-fills them via a schema default (button.restart's icon /
# device_class); without a default the user must pick the value, so the
# field keeps its main-form placement.
_PLATFORM_DEFAULTED_ADVANCED_KEYS: frozenset[str] = frozenset({"device_class", "icon"})

# A ``*.template`` entity's primary fields (``lambda`` + ``optimistic`` +
# the ``*_action`` handlers) are forced onto the main form by
# ``_promote_template_controls`` (#1324).
_TEMPLATE_ID_SUFFIX = ".template"
_OPTIMISTIC_KEY = "optimistic"
_LAMBDA_KEY = "lambda"
_ACTION_KEY_SUFFIX = "_action"

# esp32 ``framework.advanced`` fields to surface on the framework form, mapped to
# the value that enables each when ``_esp32_variant_gate`` probes it per variant.
# Variant restrictions are derived from esphome, not hand-listed here.
_ESP32_ADVANCED_VISIBLE: dict[str, bool | str] = {
    "sram1_as_iram": True,
    "minimum_chip_revision": "0.0",
    "flash_chip": "generic",
}

# ---------------------------------------------------------------------------
# CLI / main
# ---------------------------------------------------------------------------


def main() -> int:
    """Entry point — parse args, fetch schema, generate JSON."""
    logging.basicConfig(format="%(message)s", level=logging.INFO)
    # The introspection sweep probes missing platform/stem combos via
    # loader.get_platform; esphome.loader logs each expected miss at INFO.
    # Mute that noise; genuine import failures still log at ERROR.
    logging.getLogger("esphome.loader").setLevel(logging.WARNING)

    args = _parse_args()

    if args.clean:
        _clean_caches()

    version = args.version or resolve_latest_release(
        include_prereleases=args.include_prereleases,
    )
    _LOGGER.info("Using ESPHome schema version: %s", version)

    # Platform metadata (variants, board tables, wifi sets) is introspected from
    # the installed ESPHome, but the schema bundle and the stamped
    # esphome_schema_version come from *version*. They must be the same release
    # or the catalog ships one ESPHome's metadata labelled as another's.
    assert_installed_esphome(version, what="sync_components")

    schema_dir = ensure_schema(version)
    _LOGGER.info("Schema cached at: %s", schema_dir)

    catalog = build_catalog(
        schema_dir=schema_dir,
        limit=set(args.limit_component) or None,
    )
    _LOGGER.info(
        "Built catalog: %d components, %d with config entries",
        len(catalog),
        sum(1 for c in catalog if c.get("config_entries")),
    )
    _sweep_registry_rename_keys()
    _sweep_component_aliases()
    _fail_on_unhandled_renames()
    if not args.limit_component:
        _guard_migration_rules(catalog, version)
    _fail_on_unhandled_schema_shapes()

    # Collected (and guarded) before any emit so the abort below leaves
    # the tree untouched; ``build_catalog``'s import sweep has already
    # filled the live registries.
    registry_refined = {} if args.limit_component else _collect_automation_refined_types()
    if not args.limit_component:
        _fail_on_unrefined_registries(registry_refined)

    _audit_catalog_for_unit_mismatches(catalog)
    _audit_catalog_for_pin_metadata(catalog)

    _emit_split_catalog(catalog, version)

    # Second pass: walk the same schema bundle for action / condition /
    # trigger / effect registries and emit the automation catalog. Runs
    # after ``build_catalog`` so the per-component schema cache (extends
    # resolution, _convert_field's bookkeeping) is already warm. The
    # set of component ids built above is passed in so the automations
    # generator can distinguish a real ``<domain>.<platform>`` pair
    # (``switch.template`` — exists in the catalog) from an
    # organisational namespace in the schema's ``<stem>.<base>`` key
    # (``page.display`` — no ``display.page`` component): the latter
    # flattens to bare ``<domain>`` so the action surfaces whenever
    # a matching base domain is configured.
    component_ids = {c["id"] for c in catalog}
    # Skipped on a ``--limit-component`` debug run: the partial import
    # sweep leaves the live registries half-filled, which would de-refine
    # every action the missing components register.
    if not args.limit_component:
        automations = build_automations(
            schema_dir=schema_dir,
            component_ids=component_ids,
            restrictive_references=_restrictive_references(catalog),
            component_docs={c["id"]: c["docs_url"] for c in catalog if c.get("docs_url")},
            registry_groups=_collect_automation_registry_groups(),
            registry_refined=registry_refined,
            registry_ranges=_collect_automation_field_ranges(),
        )
        _LOGGER.info(
            "Built automations catalog: %d triggers, %d actions, %d conditions, %d effects",
            len(automations["triggers"]),
            len(automations["actions"]),
            len(automations["conditions"]),
            len(automations["light_effects"]),
        )
        # Guards the automations emit; components are already on disk.
        _guard_automations(automations, allow_dropped_triggers=args.allow_dropped_triggers)
        _emit_split_automations_catalog(automations, version)
    else:
        _LOGGER.warning(
            "--limit-component run: automations catalog left untouched (partial registries)"
        )

    # Per-registry pin mode flags: the long-form Mode checkboxes a given pin
    # supports depend on its registry (an I2C expander like pca9554 allows
    # only input/output), which is value-keyed, not field-keyed, so it ships
    # as one global map the frontend consults at render time. Skipped on a
    # ``--limit-component`` debug run, whose partial registry would clobber
    # the committed artifact.
    if not args.limit_component:
        stems = {cid.split(".")[-1] for cid in component_ids}
        registry_modes = _build_pin_registry_modes(stems)
        if registry_modes:
            _emit_pin_registry_modes_index(registry_modes)
            _LOGGER.info(
                "Wrote pin registry modes: %d registries -> %s",
                len(registry_modes),
                _PIN_REGISTRY_MODES_INDEX_FILE,
            )
        else:
            _LOGGER.warning(
                "Derived no pin registry modes — PIN_SCHEMA_REGISTRY empty or "
                "esphome not importable; %s left untouched",
                _PIN_REGISTRY_MODES_INDEX_FILE,
            )

        _emit_platform_capabilities_index()
        _LOGGER.info("Wrote platform capabilities -> %s", _PLATFORM_CAPABILITIES_INDEX_FILE)

        _emit_migration_rules_index(version)
        _LOGGER.info(
            "Wrote migration rules: %d rules -> %s",
            len(_MIGRATION_RULES),
            _MIGRATION_RULES_INDEX_FILE,
        )
    return 0


def _parse_args() -> argparse.Namespace:
    """Parse the sync's command line."""
    parser = argparse.ArgumentParser(
        description=(
            "Generate components.index.json + per-id body files under "
            "definitions/components/ from ESPHome's pre-built schema bundle."
        ),
    )
    parser.add_argument(
        "--version",
        help="ESPHome release tag to use (e.g. '2026.4.3'). Defaults to the latest GitHub release.",
    )
    parser.add_argument(
        "--include-prereleases",
        action="store_true",
        help="When auto-selecting the latest release, also consider prereleases.",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Wipe cached schemas and docs-derived caches before fetching.",
    )
    parser.add_argument(
        "--limit-component",
        action="append",
        default=[],
        help="If given, only emit catalog entries for the listed component "
        "ids (e.g. ``--limit-component dht --limit-component wifi``). "
        "For local debugging.",
    )
    parser.add_argument(
        "--allow-dropped-triggers",
        action="store_true",
        help="Let a committed trigger the installed esphome still accepts drop from the "
        "catalog, for a run that removes one on purpose.",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Schema fetcher (versioned, cached)
# ---------------------------------------------------------------------------


def resolve_latest_release(*, include_prereleases: bool = False) -> str:
    """Return the latest release tag from the esphome-schema repo."""
    _LOGGER.info("Fetching latest release tag from GitHub...")
    releases = json.loads(_http_get(_RELEASES_API))
    for r in releases:
        if r.get("draft"):
            continue
        if r.get("prerelease") and not include_prereleases:
            continue
        return r["tag_name"]
    msg = "No suitable release found on esphome-schema repo"
    raise RuntimeError(msg)


def ensure_schema(version: str) -> Path:
    """Download and unpack the schema bundle for *version* if not cached."""
    cache_dir = _CACHE_ROOT / f"esphome-schema-{version}"
    schema_dir = cache_dir / "schema"
    if schema_dir.exists() and any(schema_dir.iterdir()):
        return schema_dir

    cache_dir.mkdir(parents=True, exist_ok=True)
    url = _SCHEMA_URL_TEMPLATE.format(version=version)
    _LOGGER.info("Downloading %s", url)
    data = _http_get(url, timeout=120)
    with zipfile.ZipFile(BytesIO(data)) as zf:
        zf.extractall(cache_dir)

    if not schema_dir.exists():
        msg = f"Schema bundle layout unexpected — missing {schema_dir}"
        raise RuntimeError(msg)
    return schema_dir


def _clean_caches() -> None:
    """Wipe the cached schema bundles and the docs-derived caches."""
    if not _CACHE_ROOT.exists():
        return
    for d in _CACHE_ROOT.glob("esphome-schema-*"):
        shutil.rmtree(d)
    (_CACHE_ROOT / _DOCS_INDEX_CACHE_NAME).unlink(missing_ok=True)
    docs_clone = _CACHE_ROOT / _DOCS_CLONE_DIR
    if docs_clone.exists():
        shutil.rmtree(docs_clone)


def _http_get(url: str, *, timeout: int = 30) -> bytes:
    """
    GET *url* with our identifying User-Agent and return raw bytes.

    Sends ``Authorization: Bearer $GITHUB_TOKEN`` only for api.github.com
    so the releases call escapes the 60 req/hr unauthenticated cap; the
    token is never attached to the schema CDN download.
    """
    headers = {"User-Agent": _USER_AGENT}
    token = os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


# ---------------------------------------------------------------------------
# Schema loader
# ---------------------------------------------------------------------------


@dataclass
class SchemaIndex:
    """Pre-built docs index for every component in the schema bundle.

    Three indexes feed this:

    - ``esphome.json -> core.components[<id>]`` — non-platform components
      (wifi, api, esp32_ble_tracker, ...) carrying ``docs`` and
      ``dependencies`` lists.
    - ``esphome.json -> core.platforms[<domain>]`` — the platform domain
      entries themselves (sensor, switch, ...).
    - ``<domain>.json -> <domain>.components[<id>]`` — every platform-
      providing component (dht under sensor, gpio under switch, ...).
      These carry only ``docs`` (no dependencies — derive from the
      domain).

    All three are merged under one key shape so callers don't need to
    know which index a component lives in.
    """

    # Maps the catalog id (``<domain>.<stem>`` for platform-providing
    # components, bare id otherwise) to its metadata block.
    metadata: dict[str, dict[str, Any]] = field(default_factory=dict)


def load_index(schema_dir: Path) -> SchemaIndex:
    """
    Read every index in the bundle into one merged SchemaIndex.

    Also refreshes ``_PLATFORM_DOMAINS`` from the fresh bundle's
    ``core.platforms`` (upstream's ``IS_PLATFORM_COMPONENT`` set):
    a bundle with no ``core.platforms`` fails loud, and an added or
    dropped domain logs a warning.
    """
    metadata: dict[str, dict[str, Any]] = {}

    # 1. esphome.json — core.components and core.platforms.
    try:
        core = (json.loads((schema_dir / "esphome.json").read_text()) or {}).get("core") or {}
    except FileNotFoundError:
        core = {}
    for cid, meta in (core.get("components") or {}).items():
        metadata[cid] = meta or {}
    platforms = core.get("platforms") or {}
    for pid, meta in platforms.items():
        metadata[pid] = meta or {}

    if not platforms:
        raise SystemExit(
            f"Schema bundle at {schema_dir} has no core.platforms (esphome.json missing or "
            "empty); refusing to sync against the stale shipped domain set."
        )
    _refresh_platform_domains(frozenset(platforms))

    # 2. Each <domain>.json — domain.components map. Key under both the
    # bare stem and the qualified ``<domain>.<stem>`` form so lookups
    # work regardless of which the caller has on hand. Sorted so
    # ``setdefault`` keeps the same domain's metadata on every run
    # when two domains describe the same stem.
    for domain in sorted(_PLATFORM_DOMAINS):
        domain_file = schema_dir / f"{domain}.json"
        if not domain_file.exists():
            continue
        try:
            domain_raw = json.loads(domain_file.read_text())
        except Exception:  # noqa: S112 — index-only file, broken JSON is non-fatal
            continue
        section = domain_raw.get(domain) or {}
        for cid, meta in (section.get("components") or {}).items():
            qualified = f"{domain}.{cid}"
            metadata.setdefault(qualified, meta or {})
            metadata.setdefault(cid, meta or {})

    return SchemaIndex(metadata=metadata)


def _refresh_platform_domains(fresh_domains: frozenset[str]) -> None:
    """Replace ``_PLATFORM_DOMAINS``, warning on each added or dropped domain."""
    global _PLATFORM_DOMAINS  # noqa: PLW0603 — sync-wide refresh; every consumer runs after load_index
    if dropped := sorted(_PLATFORM_DOMAINS - fresh_domains):
        _LOGGER.warning(
            "Platform domain(s) in the shipped catalog but absent from the fresh "
            "schema bundle: %s. Expected for a genuine upstream removal; check the "
            "catalog diff if not.",
            dropped,
        )
    if added := sorted(fresh_domains - _PLATFORM_DOMAINS):
        _LOGGER.warning(
            "New upstream platform domain(s): %s",
            added,
        )
    _PLATFORM_DOMAINS = fresh_domains


def iter_schema_files(schema_dir: Path) -> Iterable[Path]:
    """Yield every <component>.json under *schema_dir*."""
    yield from sorted(schema_dir.glob("*.json"))


# ---------------------------------------------------------------------------
# Description cleaner
# ---------------------------------------------------------------------------


# Leading ``**type**:`` prefix pasted in front of every field doc.
_DOCS_TYPE_PREFIX = re.compile(
    r"^\*\*[^*]+\*\*\s*[:\-]\s*",
)

# Trailing ``*See also: [Name](url)*`` link — we extract the URL as
# help_link / docs_url and then drop the footer from the description.
_DOCS_SEE_ALSO = re.compile(
    r"\s*\*See also:\s*\[([^\]]+)\]\(([^)]+)\)\*\s*$",
)

# A docs body that is only the section heading with no prose under it
# (e.g. e131's schema docs).
_CONFIG_VARS_BOILERPLATE = re.compile(r"\*\*Configuration variables:?\*\*:?")


@dataclass
class CleanedDocs:
    text: str
    name: str | None = None  # extracted from "[Name](url)" link
    url: str | None = None


def clean_docs(raw: str | None) -> CleanedDocs:
    """
    Strip type prefix and ``See also`` footer; surface both as fields.

    A body that is exactly ``"None"`` (ESPHome's empty-docstring sentinel)
    becomes empty text, keeping any extracted name/url.
    """
    if not raw:
        return CleanedDocs("")
    text = raw.strip()
    name: str | None = None
    url: str | None = None
    m = _DOCS_SEE_ALSO.search(text)
    if m:
        name = m.group(1).strip()
        url = m.group(2).strip()
        text = text[: m.start()].rstrip()
    text = _DOCS_TYPE_PREFIX.sub("", text).strip()
    # ESPHome's schema dump serializes a missing docstring as the literal
    # string "None" (often with a real See-also footer); a bare
    # "**Configuration variables:**" heading is the same no-prose shape.
    # Treat the body as absent so the MDX backfill can fill in. Keep the
    # extracted name/url.
    if text == "None" or _CONFIG_VARS_BOILERPLATE.fullmatch(text):
        text = ""
    return CleanedDocs(text=text, name=name, url=url)


# ---------------------------------------------------------------------------
# Build catalog (top-level)
# ---------------------------------------------------------------------------


def build_catalog(
    *,
    schema_dir: Path,
    limit: set[str] | None = None,
) -> list[dict]:
    """Walk every schema file and produce ConfigCatalogEntry-shaped dicts."""
    index = load_index(schema_dir)
    image_map = load_image_map()
    _require_image_map(image_map)
    out: list[dict] = []
    for path in iter_schema_files(schema_dir):
        try:
            entries = build_entries_from_file(path, index, schema_dir, image_map)
        except Exception:
            _LOGGER.exception("Failed to build catalog entries from %s", path.name)
            continue
        for entry in entries:
            if limit and entry["id"] not in limit:
                continue
            # Skip ESPHome internal-helper / auto-load-target
            # components — they're noise in the picker. The runtime
            # ``ComponentCatalog.load`` carries the same filter so
            # this stays a redundant belt-and-braces; the actual
            # bug fix is the runtime side.
            if entry["id"] in _INTERNAL_COMPONENT_IDS:
                continue
            out.append(entry)

    # Before every later pass so they all see final ids.
    _fold_component_aliases(out, _component_aliases(), check_canonicals=not limit)

    # Workaround for an upstream esphome.io bug: see
    # ``_repair_field_bullet_descriptions``.
    _repair_field_bullet_descriptions(out)

    # Layer MDX-frontmatter descriptions onto components whose
    # schema-supplied description is empty. This patches the upstream
    # gap where the prebuilt schema's component index lists per-platform
    # components with only ``dependencies`` (e.g. ``ota.esphome``,
    # ``ota.http_request``).
    _backfill_descriptions_from_mdx(out)

    # Prepend a markdown hint to each constraint-involved field's
    # description so an older frontend (one that doesn't yet
    # consume ``required_groups`` / ``group``) still surfaces the
    # rule to the user as readable prose — issue #924. Drops out
    # naturally once the FE renders the structured fields inline.
    # After the MDX backfill: the backfill fills only description-less
    # fields, so an earlier hint would block the prose and help_link.
    for entry in out:
        _annotate_constraint_descriptions(entry)

    # After the MDX backfill so a real MDX title still wins.
    _fix_borrowed_page_titles(out, _components_with_own_docs_page())

    # Synthesise umbrella entries for legacy bare-key domains so that
    # ``get_component("ota")`` / ``get_component("time")`` resolve for
    # users still on the pre-platform YAML form. Runs after MDX
    # backfill so the umbrellas live alongside fully-populated
    # platform entries.
    #
    # Skipped under ``--limit-component`` because the umbrella
    # description enumerates every platform in *out* — on a filtered
    # catalog that list would only reflect the surviving subset and
    # mislead the reader. ``--limit-component`` is documented as a
    # local-debugging knob, so debugging individual platform entries
    # doesn't need the umbrellas anyway.
    if not limit:
        _inject_umbrella_entries(out)

    # After every docs_url rewrite above so segment-parsing passes never
    # see a fragment.
    _attach_docs_anchors(out, _load_docs_page_index())

    # Curated tables are checked at their home: the entry repair below
    # would silently heal a stale hand-written link.
    _assert_curated_help_links_valid(_load_docs_page_index())

    # After the anchor pass so the fallback help_link is the final URL.
    _repair_help_links(out, _load_docs_page_index())

    _resolve_provides(out, schema_dir)
    # Reads ``provides_id_paths``, so after the provides pass.
    _resolve_reference_classes(out)
    _apply_libretiny_family_provides(out)
    _apply_libretiny_family_options(out)

    # After the alias fold and per-entry writers so hub constraints reach
    # transitive dependents.
    _propagate_platform_constraints(out)

    # Multi-instance status needs the whole-catalog multi_conf + provides view.
    _apply_auto_loaded_reference_advanced_all(out)

    # Must run after the reference-advanced pass: that pass reads ``multi_conf``
    # through ``_multi_instance_targets``, so stamping platform stems earlier
    # would suppress advanced-promotion of auto-loaded singleton refs. Platform
    # domains are unbounded YAML lists, so every platform entry is repeatable.
    _mark_platform_domains_multi_conf(out)

    # Final pass over every description (schema- and MDX-derived alike): strip
    # leaked fenced-code examples and dangling ``One of:`` list-introducers.
    tidied = _tidy_all_descriptions(out)
    _LOGGER.info("Tidied %d description(s): stripped code fences / dangling introducers", tidied)

    _assert_docs_urls_valid(out, _load_docs_page_index())

    return out


def _mark_platform_domains_multi_conf(entries: list[dict]) -> None:
    """Stamp ``multi_conf`` on every platform-domain entry; they're list members."""
    for entry in entries:
        domain, _, stem = entry["id"].partition(".")
        if stem and domain in _PLATFORM_DOMAINS:
            entry["multi_conf"] = True


def _component_aliases() -> dict[str, str]:
    """Map each esphome component ALIAS to its canonical component id."""
    loader = _get_esphome_loader()
    # _sweep_component_aliases owns the abort when the alias API is unavailable.
    if loader is None or getattr(loader, "get_alias_metadata", None) is None:
        return {}
    return {legacy: meta.canonical for legacy, meta in loader.get_alias_metadata().items()}


def _fold_component_aliases(
    entries: list[dict], aliases: dict[str, str], *, check_canonicals: bool
) -> None:
    """
    Respell alias-spelled ``dependencies`` to the canonical component id.

    Fails the sync when an alias id reached *entries* (the bundle dropped its
    ``alias_of`` tag) or, with *check_canonicals*, an alias's canonical is missing.
    """
    # Platform providers ship as ``<domain>.<stem>``; alias names are bare stems.
    names = {entry["id"].rpartition(".")[2] for entry in entries}
    if leaked := sorted(names & aliases.keys()):
        raise SystemExit(f"schema bundle ships component ALIASES without alias_of: {leaked}")
    if check_canonicals and (orphaned := sorted(set(aliases.values()) - names)):
        raise SystemExit(f"component ALIAS canonicals missing from the catalog: {orphaned}")
    for entry in entries:
        deps = entry.get("dependencies")
        if deps and any(dep in aliases for dep in deps):
            entry["dependencies"] = list(dict.fromkeys(aliases.get(dep, dep) for dep in deps))


def _fix_borrowed_page_titles(entries: list[dict], own_page_ids: frozenset[str]) -> None:
    """
    Re-derive metadata borrowed from another component's docs page.

    Two borrow shapes, both rewritten in-place:

    - A component links another's *top-level* page (``preferences`` ->
      ``components/esphome``): re-derive only the name; the shared page stays.
    - A *bare* component that owns its own docs page (in *own_page_ids*) links a
      *platform* sub-page ``<domain>/<stem>`` owned by ``<domain>.<stem>``
      (``lvgl`` took ``number.lvgl``'s page, ``audio_file`` took
      ``media_source.audio_file``'s): reset to its own identity — name, docs_url,
      and drop the borrowed description / image. The own-page gate is what
      distinguishes this from a single-platform component legitimately
      documented under its category (``adc128s102`` -> ``sensor/adc128s102``),
      which must keep its page-derived name.
    """
    ids = {entry["id"] for entry in entries}
    for entry in entries:
        cid = entry["id"]
        stem = cid.split(".", 1)[-1]
        segs = (entry.get("docs_url") or "").rstrip("/").split("/")
        if len(segs) < 2:
            continue
        slug, parent = segs[-1], segs[-2]
        if parent == "components":
            # Same page or a same-family variant (``pn532_spi`` -> ``pn532``):
            # the shared title is correct. A platform-domain landing page
            # (``e131`` -> ``components/light``) is a borrow even though no
            # bare ``light`` catalog id exists.
            if (
                slug
                and slug != stem
                and not stem.startswith(slug)
                and (slug in ids or slug in _PLATFORM_DOMAINS)
            ):
                entry["name"] = _name_from_stem(stem)
            continue
        if cid in own_page_ids and slug == stem and "." not in cid and f"{parent}.{slug}" in ids:
            entry["name"] = _name_from_stem(stem)
            entry["docs_url"] = _derive_docs_url(cid)
            entry["description"] = ""
            entry["image_url"] = ""


def _attach_docs_anchors(entries: list[dict], pages: Mapping[str, str]) -> None:
    """
    Attach a validated ``#section`` anchor to entries that need one; pops both scratch keys.

    A rescue anchor applies only while the entry still points at the page it
    was found on; a See-also anchor only on a platform-domain landing page,
    repaired via the config-example section when upstream's is invalid.
    """
    for entry in entries:
        rescue = entry.pop("_docs_anchor", None)
        seealso = entry.pop("_docs_anchor_seealso", None)
        url = entry.get("docs_url") or ""
        path = _docs_page_path(url)
        if not path or path not in pages:
            continue
        if rescue:
            rescue_path, slug = rescue
            if rescue_path == path:
                entry["docs_url"] = f"{url}#{slug}"
            continue
        # Landing pages only: the runtime stem-alias dedupe keys on the full
        # URL string (controllers/components/controller.py stem_candidates),
        # so anchoring shared non-landing pages would split those buckets.
        if seealso and path in _PLATFORM_DOMAINS:
            if seealso not in _page_anchor_set(pages[path]):
                seealso = _find_component_section(pages[path], entry["id"])
            if seealso and seealso in _page_anchor_set(pages[path]):
                entry["docs_url"] = f"{url}#{seealso}"


def _iter_config_entries(config_entries: list[dict]) -> Iterator[dict]:
    """Depth-first walk over config entries and their nested children."""
    for entry in config_entries:
        yield entry
        yield from _iter_config_entries(entry.get("config_entries") or [])


def _link_status(url: str, pages: Mapping[str, str]) -> tuple[str, str, str]:
    """
    Classify a docs link against the page tree: ``(status, page_path, fragment)``.

    Status is ``non_component`` (not a ``/components/`` URL), ``ok``,
    ``dead_page``, or ``dead_anchor``.
    """
    path = _docs_page_path(url)
    if path is None:
        return "non_component", "", ""
    fragment = url.split("#", 1)[1] if "#" in url else ""
    if path not in pages:
        return "dead_page", path, fragment
    if fragment and fragment not in _page_anchor_set(pages[path]):
        return "dead_anchor", path, fragment
    return "ok", path, fragment


def _repair_help_links(entries: list[dict], pages: Mapping[str, str]) -> None:
    """
    Repair per-field help_links naming a docs page or anchor that doesn't exist.

    A dead page falls back to the component's own resolved ``docs_url`` (the
    key is dropped when there is none); a dead anchor on a live page remaps
    to the unique live anchor with the same alphanumerics, else strips to the
    bare page. Links outside ``/components/`` pass through untouched.
    """
    repointed = dropped = remapped = stripped = 0
    for component in entries:
        fallback = component.get("docs_url") or ""
        for entry in _iter_config_entries(component.get("config_entries") or []):
            link = entry.get("help_link") or ""
            status, path, fragment = _link_status(link, pages)
            if status == "dead_page":
                if not fallback:
                    del entry["help_link"]
                    dropped += 1
                    continue
                link = fallback
                entry["help_link"] = link
                repointed += 1
                status, path, fragment = _link_status(link, pages)
            if status != "dead_anchor":
                continue
            anchor = _remap_stale_fragment(fragment, _page_anchor_set(pages[path]))
            if anchor:
                entry["help_link"] = f"{_strip_anchor(link)}#{anchor}"
                remapped += 1
            else:
                entry["help_link"] = _strip_anchor(link)
                stripped += 1
    if repointed or dropped or remapped or stripped:
        _LOGGER.info(
            "Repaired help links: %d repointed to the component page, %d dropped, "
            "%d stale anchors remapped, %d dead anchors stripped",
            repointed,
            dropped,
            remapped,
            stripped,
        )


def _slug_norm(s: str) -> str:
    """Slug-comparison key: lowercase alphanumerics only."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


@cache
def _remap_stale_fragment(fragment: str, anchors: frozenset[str]) -> str | None:
    """Find the unique live anchor sharing *fragment*'s alphanumerics, else None."""
    norm = _slug_norm(fragment)
    hits = [a for a in anchors if _slug_norm(a) == norm]
    return hits[0] if len(hits) == 1 else None


def _assert_curated_help_links_valid(pages: Mapping[str, str]) -> None:
    """Fail the sync when a hand-written override help_link names a dead page or anchor."""

    def walk(obj: Any) -> Iterator[str]:
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key == "help_link" and isinstance(value, str):
                    yield value
                else:
                    yield from walk(value)
        elif isinstance(obj, (list, tuple)):
            for value in obj:
                yield from walk(value)

    # Discovered from the module globals so a new override table is
    # covered on arrival.
    bad = [
        f"{name}: {link} ({status})"
        for name, obj in globals().items()
        if isinstance(obj, (dict, list, tuple))
        for link in walk(obj)
        if (status := _link_status(link, pages)[0]) in ("dead_page", "dead_anchor")
    ]
    if bad:
        raise SystemExit("curated help_link validation failed:\n  " + "\n  ".join(bad))


def _assert_docs_urls_valid(entries: list[dict], pages: Mapping[str, str]) -> None:
    """Fail the sync when a docs_url or help_link names a missing page or anchor."""

    def check(owner: str, url: str, *, require_components: bool = False) -> None:
        if not url:
            return
        status = _link_status(url, pages)[0]
        if status == "dead_page" or (status == "non_component" and require_components):
            bad.append(f"{owner}: {url} (no such docs page)")
        elif status == "dead_anchor":
            bad.append(f"{owner}: {url} (no such anchor)")

    bad: list[str] = []
    for entry in entries:
        check(entry["id"], entry.get("docs_url") or "", require_components=True)
        for centry in _iter_config_entries(entry.get("config_entries") or []):
            check(f"{entry['id']} help_link", centry.get("help_link") or "")
    if bad:
        raise SystemExit("docs_url validation failed:\n  " + "\n  ".join(bad))


#: ``{hub id: (typed_key, {variant: id classes})}`` for the typed hubs.
_HubVariants = dict[str, tuple[str, dict[str, list[str]]]]


def _resolve_reference_classes(entries: list[dict]) -> None:
    """Keep ``references_class`` only where a candidate fails it; annotate those, in place."""
    provided, variants = _declared_id_classes(entries)
    failing, restrictive = _failing_declarers(entries, provided)
    by_id = {entry["id"]: entry for entry in entries}
    for entry in entries:
        _prune_reference_classes(entry.get("config_entries") or [], restrictive)
        _apply_hub_variant_constraints(entry, by_id, variants)
    for component_id in failing:
        entry = by_id[component_id]
        if component_id not in variants:
            entry["id_classes"] = sorted(provided[component_id][0])
            continue
        typed_key, per_variant = variants[component_id]
        entry["id_classes_by_variant"] = {
            typed_key: {name: sorted(classes) for name, classes in sorted(per_variant.items())}
        }
        # An unset discriminator declares the default variant's classes; a
        # required one (``output.template``) has no default and ships none.
        default = _default_variant(entry, typed_key)
        if default is not None and default not in per_variant:
            raise SystemExit(
                f"{component_id}: {typed_key} defaults to {default!r}, "
                f"not one of its variants {sorted(per_variant)}"
            )
        entry["id_classes"] = sorted(per_variant.get(default, []))


def _restrictive_references(entries: list[dict]) -> set[tuple[str, str]]:
    """Return the ``(references_component, references_class)`` pairs *entries* kept."""
    pairs: set[tuple[str, str]] = set()

    def collect(field: dict, _path: tuple[str, ...]) -> None:
        if field.get("references_class"):
            pairs.add((field["references_component"], field["references_class"]))

    for entry in entries:
        _walk_catalog_entries(entry.get("config_entries") or [], collect)
    return pairs


def _declared_id_classes(entries: list[dict]) -> tuple[dict[str, list[set[str]]], _HubVariants]:
    """Pop the id class scratch and return each offered declarer's sets, one per hub variant."""
    provided: dict[str, list[set[str]]] = {}
    variants: _HubVariants = {}
    for entry in entries:
        classes = entry.pop("_root_id_classes", None)
        variant = entry.pop("_variant_id_classes", None)
        if isinstance(variant, _UntypedVariant):
            # A typed hub with an untyped variant cannot be judged per variant, and its
            # root set is the union over the typed ones: leave it out of the pool. That
            # also drops it as evidence, so a class only this hub declares stops
            # filtering its siblings; fail open for the whole domain, on purpose.
            _LOGGER.warning(
                "%s: variant %r has no id class; left unfiltered", entry["id"], variant.name
            )
            continue
        own = (entry.get("provides_id_paths") or {}).get(entry["id"].split(".", 1)[0])
        # Own-domain ids that are all nested: the picker never offers the root id.
        if not classes or (own and not any(len(path) == 1 for path in own)):
            continue
        if variant and len({frozenset(v) for v in variant[1].values()}) > 1:
            variants[entry["id"]] = variant
            provided[entry["id"]] = [set(v) for v in variant[1].values()]
        else:
            provided[entry["id"]] = [classes]
    return provided, variants


def _failing_declarers(
    entries: list[dict], provided: dict[str, list[set[str]]]
) -> tuple[set[str], set[tuple[str, str]]]:
    """Return the declarers some reference rejects, and those restrictive references."""
    by_domain: dict[str, list[str]] = {}
    for component_id in provided:
        by_domain.setdefault(component_id.split(".", 1)[0], []).append(component_id)

    failing: set[str] = set()
    restrictive: set[tuple[str, str]] = set()

    def note(field: dict, _path: tuple[str, ...]) -> None:
        domain, cls = field.get("references_component"), field.get("references_class")
        if not domain or not cls:
            return
        declarers = by_domain.get(domain, ())
        failed = [cid for cid in declarers if any(cls not in c for c in provided[cid])]
        # No offered declarer provides it: the bundle cannot name the
        # candidates, so leave it unfiltered.
        if failed and any(cls in c for cid in declarers for c in provided[cid]):
            restrictive.add((domain, cls))
            failing.update(failed)

    for entry in entries:
        _walk_catalog_entries(entry.get("config_entries") or [], note)
    return failing, restrictive


def _prune_reference_classes(config_entries: list[dict], restrictive: set[tuple[str, str]]) -> None:
    """Drop ``references_class`` from every reference outside *restrictive*."""

    def prune(field: dict, _path: tuple[str, ...]) -> None:
        if (field.get("references_component"), field.get("references_class")) not in restrictive:
            # Popped, not nulled: automation entries are already default-stripped.
            field.pop("references_class", None)

    _walk_catalog_entries(config_entries, prune)


def _prune_automation_reference_classes(
    automations: dict[str, list[dict]], restrictive: set[tuple[str, str]]
) -> None:
    """Apply the components' restrictive set to every automation reference."""
    for group in automations.values():
        for item in group:
            _prune_reference_classes(item.get("config_entries") or [], restrictive)


def _default_variant(hub: dict, typed_key: str) -> Any:
    """Return the default of *hub*'s *typed_key* discriminator entry, None when it has none."""
    discriminator = next(
        (e for e in hub.get("config_entries") or [] if e.get("key") == typed_key), None
    )
    if discriminator is None:
        raise SystemExit(f"{hub['id']}: no config entry for its discriminator {typed_key!r}")
    return discriminator.get("default_value")


def _apply_hub_variant_constraints(
    entry: dict, by_id: dict[str, dict], variants: _HubVariants
) -> None:
    """Record the non-default typed hub variants *entry*'s references can all use."""

    def visit(field: dict, _path: tuple[str, ...]) -> None:
        hub, cls = field.get("references_component"), field.get("references_class")
        if not cls or hub not in variants or hub == entry["id"]:
            return
        typed_key, per_variant = variants[hub]
        qualifying = [name for name, classes in per_variant.items() if cls in classes]
        # Nothing to seed when no variant provides the class (another declarer
        # does) or the default one already does.
        if not qualifying or _default_variant(by_id[hub], typed_key) in qualifying:
            return
        constraints = entry.setdefault("bus_constraints", {}).setdefault(hub, {})
        # Narrow what an earlier reference or the component's own validator
        # recorded; only variants nothing can share are a contradiction.
        recorded = constraints.get(typed_key)
        allowed = set(qualifying)
        if recorded is not None:
            allowed &= set(recorded) if isinstance(recorded, list) else {recorded}
        if not allowed:
            raise SystemExit(
                f"{entry['id']}: bus_constraints[{hub}][{typed_key}] is "
                f"{recorded!r} but {cls} needs one of {sorted(qualifying)}"
            )
        # One variant is an exact match; several are a choice set, first = default.
        constraints[typed_key] = min(allowed) if len(allowed) == 1 else sorted(allowed)

    _walk_catalog_entries(entry.get("config_entries") or [], visit)


def _id_class_scratch(section: dict, impl_paths: dict[str, list[list[str]]]) -> dict[str, Any]:
    """Return the scratch fields ``_resolve_reference_classes`` consumes."""
    return {
        "_root_id_classes": {
            cls
            for cls, paths in impl_paths.items()
            if "::" in cls and any(len(path) == 1 for path in paths)
        },
        "_variant_id_classes": _variant_id_classes(section),
    }


@dataclass(frozen=True, slots=True)
class _UntypedVariant:
    """A typed hub the bundle cannot judge: *name* is the first variant with no id class."""

    typed_key: str
    name: str


def _variant_id_classes(
    section: dict,
) -> tuple[str, dict[str, list[str]]] | _UntypedVariant | None:
    """``(typed_key, {variant: id classes})`` for a typed hub, its ``_UntypedVariant``, or None."""
    config_schema = _config_schema(section)
    typed_key = config_schema.get("typed_key")
    if not _is_typed_node(config_schema) or not isinstance(typed_key, str):
        return None
    out: dict[str, list[str]] = {}
    for name, node in config_schema["types"].items():
        config_vars = node.get("config_vars") if isinstance(node, dict) else None
        id_entry = (config_vars or {}).get("id")
        id_type = id_entry.get("id_type") if isinstance(id_entry, dict) else None
        cls = id_type.get("class") if isinstance(id_type, dict) else None
        if not isinstance(cls, str) or "::" not in cls:
            return _UntypedVariant(typed_key, name)
        parents = [p for p in id_type.get("parents") or [] if isinstance(p, str) and "::" in p]
        out[name] = [cls, *parents]
    return typed_key, out


def _resolve_provides(entries: list[dict], schema_dir: Path) -> None:
    """
    Fill each component's ``provides`` from referenced interface classes.

    Provides ``ns`` when an id class is a referenced ``use_id`` target.
    Cross-domain namespaces (``voltage_sampler``) always count; the
    component's *own* domain counts only when a providing id sits at a
    nested path (a multi-entity platform's ``temperature.id``) — a
    root-only own-domain id already resolves via the top-level-key scan.
    For each *nested* providing id (path deeper than the component root),
    records a path under ``provides_id_paths[ns]`` so the frontend
    descends to it instead of the section's own id; a same-domain entry
    also keeps its root path so hybrid platforms (``pulse_counter``: the
    root id is itself the entity) stay offerable. A namespace's paths are
    deduped and sorted for a stable, walk-order-independent catalog.
    Pops the ``_impl_class_paths`` scratch field. In-place.
    """
    referenced = _collect_referenced_classes(schema_dir)
    for entry in entries:
        impl_paths = entry.pop("_impl_class_paths", {})
        own_domain = entry["id"].split(".", 1)[0]
        provides: set[str] = set()
        id_paths: dict[str, set[tuple[str, ...]]] = {}
        for cls in impl_paths.keys() & referenced:
            namespace = _reference_namespace(cls)
            if not namespace:
                continue
            paths = {tuple(p) for p in impl_paths[cls]}
            nested = {p for p in paths if len(p) > 1}
            same_domain = namespace == own_domain
            if same_domain and not nested:
                continue
            provides.add(namespace)
            # Same-domain keeps the root path too (a hybrid's own id is the
            # entity); cross-domain roots resolve via the section id.
            keep = paths if same_domain else nested
            if keep:
                id_paths.setdefault(namespace, set()).update(keep)
        entry["provides"] = sorted(provides)
        entry["provides_id_paths"] = {
            ns: [list(p) for p in sorted(paths)] for ns, paths in sorted(id_paths.items())
        }


def _apply_libretiny_family_provides(entries: list[dict]) -> None:
    """Make every libretiny family platform ``provides`` libretiny.

    The families ``AUTO_LOAD`` libretiny, so an ``rtl87xx:`` block already
    satisfies a ``libretiny`` dependency; advertising it lets the frontend
    skip the (invalid) "add a second platform block" prompt.
    """
    families = set(_libretiny_families())
    for entry in entries:
        if entry["id"] in families:
            entry["provides"] = sorted({*entry.get("provides", ()), "libretiny"})


def _apply_libretiny_family_options(entries: list[dict]) -> None:
    """
    Narrow each libretiny platform's ``family`` options to its own chips.

    The schema's ``family`` enum is the shared all-platform ``FAMILIES``
    list; the platform restriction lives only in ``FAMILY_COMPONENT``.
    """
    from esphome.components.libretiny.const import FAMILY_COMPONENT

    platforms = set(_libretiny_families())
    for entry in entries:
        if entry["id"] not in platforms:
            continue
        for var in entry.get("config_entries", ()):
            if var.get("key") != "family" or not var.get("options"):
                continue
            kept = [o for o in var["options"] if FAMILY_COMPONENT.get(o["value"]) == entry["id"]]
            if not kept:
                raise RuntimeError(f"no FAMILY_COMPONENT family maps to platform {entry['id']!r}")
            var["options"] = kept


def _propagate_platform_constraints(entries: list[dict]) -> None:
    """
    Narrow ``supported_platforms`` through transitive dependencies.

    Unknown dependency names and unconstrained dependencies don't narrow.
    """
    by_id = {entry["id"]: entry for entry in entries}
    changed = True
    while changed:
        changed = False
        for entry in entries:
            own = set(entry.get("supported_platforms") or ())
            constraints = [own] if own else []
            constraints += [
                set(platforms)
                for dep in entry.get("dependencies") or ()
                if (platforms := by_id.get(dep, {}).get("supported_platforms"))
            ]
            if not constraints:
                continue
            narrowed = set.intersection(*constraints)
            if not narrowed:
                # An empty list ships as "every platform" (the wire default),
                # so a disjoint intersection must fail the sync, not emit.
                raise RuntimeError(
                    f"{entry['id']}: dependency platform constraints are disjoint "
                    f"(own {sorted(own)}, dependencies {entry.get('dependencies')})"
                )
            if narrowed == own:
                continue
            entry["supported_platforms"] = sorted(narrowed)
            changed = True


# Matches a description that is actually the first bullet of an MDX
# ``### Configuration variables`` list — ``- **<key>** (*Optional*):`` or
# the ``*Required*`` variant. Used by ``_repair_field_bullet_descriptions``.
_FIELD_BULLET_PATTERN = re.compile(
    r"^-?\s*\*\*[A-Za-z_][\w]*\*\*\s*\(\s*\*(?:Optional|Required)\*\s*\)\s*[:\-]",
)


def _repair_field_bullet_descriptions(entries: list[dict]) -> None:
    """
    Repair descriptions baked from a stray first bullet of an MDX list.

    Workaround for an upstream bug in ``esphome.io``'s
    ``script/schema_doc.py``: when an MDX page documents a platform
    component with ``## <Platform>`` -> ``### Configuration variables``
    (no prose intro between the two headings -- ``debug.mdx`` is the
    canonical example), the generator's ``md_get_paragraph`` skips the
    headings but then accepts the first ``- **field** (*Optional*):``
    bullet as the paragraph, baking that bullet into the platform
    component's ``docs`` field. Affects ``sensor.debug`` /
    ``text_sensor.debug`` at the time of writing.

    For each affected ``<domain>.<stem>`` entry, swap the bullet for the
    catalog's own bare-stem entry's description -- that's the umbrella
    component the user is actually enabling when picking the entry from
    the wizard, and its description is the rich prose intro from the
    same MDX file. Skipped when ``<domain>`` is one of the synthetic-
    umbrella domains (``_UMBRELLA_ENTRIES`` -- currently ``ota``,
    ``time``), because in those cases ``<stem>`` is a platform name
    rather than a sub-component (``ota.esphome``'s stem ``esphome``
    would resolve to the unrelated core ``esphome`` component).
    Entries with no usable umbrella are left cleared so the downstream
    MDX backfill gets a turn.

    Remove this whole function (and the regex above) when the upstream
    fix lands and the schema bundle stops emitting these descriptions.
    """
    umbrella_domains = {spec["id"] for spec in _UMBRELLA_ENTRIES}
    by_id: dict[str, dict] = {e["id"]: e for e in entries}
    repaired = 0
    cleared = 0
    for entry in entries:
        desc = (entry.get("description") or "").strip()
        if not desc or not _FIELD_BULLET_PATTERN.match(desc):
            continue
        cid = entry["id"]
        umbrella_desc = ""
        if "." in cid:
            domain, stem = cid.split(".", 1)
            if domain not in umbrella_domains:
                umbrella = by_id.get(stem)
                if umbrella is not None:
                    umbrella_desc = (umbrella.get("description") or "").strip()
        if umbrella_desc:
            entry["description"] = umbrella_desc
            repaired += 1
        else:
            entry["description"] = ""
            cleared += 1
    if repaired or cleared:
        _LOGGER.info(
            "Repaired %d field-bullet description(s) from umbrella, cleared %d "
            "(upstream esphome.io bug)",
            repaired,
            cleared,
        )


def _backfill_descriptions_from_mdx(entries: list[dict]) -> None:
    """Fill empty names, descriptions and field docs from the docs MDX.

    The prebuilt schema's index sometimes only lists ``dependencies``
    for a component, and the per-field schema entries often omit the
    ``docs`` field entirely (notably the OTA platforms). The MDX docs
    page carries:

    - a curated frontmatter ``title:`` (e.g. "ESPHome OTA Updates" for
      ota.esphome — preferred over the stem-derived "ESPHome" we'd
      otherwise produce when the schema has no See-also link)
    - a frontmatter / intro ``description:``
    - a ``## Configuration variables`` bullet list of per-field docs

    Also resolves each entry's ``docs_url`` against the real docs-page
    tree; fails the sync when the docs repo can't be cloned/fetched.
    """
    pages = _load_docs_page_index()
    descriptions = _load_mdx_descriptions()
    field_descriptions = _load_mdx_field_descriptions()
    field_sections = _load_mdx_field_sections()
    titles = _load_mdx_titles()
    # Titles stay un-aliased so the chip families keep distinct names.
    aliases = _shared_docs_page_aliases(descriptions.keys())

    backfilled_components = 0
    backfilled_names = 0
    backfilled_fields = 0
    backfilled_nested = 0
    for entry in entries:
        cid = entry["id"]
        stem = cid.split(".", 1)[-1]
        alias = aliases.get(cid)

        # Name: when the schema had no See-also link, ``_resolve_name``
        # fell back to a title-cased stem (e.g. "ESPHome" for
        # ``ota.esphome``). The MDX title is more informative.
        if entry.get("name") == _stem_to_label(stem):
            mdx_title = titles.get(cid) or titles.get(stem)
            if mdx_title:
                entry["name"] = mdx_title
                backfilled_names += 1

        # Component-level description.
        if not (entry.get("description") or "").strip():
            text = (
                descriptions.get(cid)
                or descriptions.get(stem)
                or (descriptions.get(alias) if alias else None)
            )
            if text:
                entry["description"] = text
                backfilled_components += 1

        # docs_url: validate the schema's See-also page against the real
        # docs tree and fall back through progressively broader candidates.
        # Before the field backfill below so help_link fragments are built
        # from the corrected page. A component no page documents ships no
        # link at all — the frontend hides "More info".
        url, anchor = _resolve_docs_url(entry.get("docs_url") or "", alias or cid, pages)
        entry["docs_url"] = url
        if anchor:
            entry["_docs_anchor"] = anchor

        # Per-field descriptions inside config_entries.
        field_map = (
            field_descriptions.get(cid)
            or field_descriptions.get(stem)
            or (field_descriptions.get(alias) if alias else None)
            or {}
        )
        if field_map:
            backfilled_fields += _apply_field_descriptions(
                entry.get("config_entries") or [],
                field_map,
                docs_url=entry.get("docs_url") or "",
            )

        # Nested fields: match each nested node to the docs section documenting it.
        sections = (
            field_sections.get(cid)
            or field_sections.get(stem)
            or (field_sections.get(alias) if alias else None)
        )
        if sections:
            backfilled_nested += _apply_nested_field_sections(
                entry.get("config_entries") or [],
                sections,
                docs_url=entry.get("docs_url") or "",
            )

    if backfilled_components or backfilled_fields or backfilled_names or backfilled_nested:
        _LOGGER.info(
            "Backfilled from docs MDX: %d names, %d descriptions, %d fields, %d nested fields",
            backfilled_names,
            backfilled_components,
            backfilled_fields,
            backfilled_nested,
        )


def _inject_umbrella_entries(entries: list[dict]) -> None:
    """
    Add synthetic catalog entries for legacy bare-key domains.

    See ``_UMBRELLA_ENTRIES`` for the configured domains and their
    implicit default platforms. The description for each umbrella
    lists every platform present in *entries* under that domain so
    the text stays in sync with the schema as platforms are added or
    removed. Image URL is borrowed from the default platform's entry
    when available so the umbrella renders with the same icon.

    Skips an umbrella whose domain id already exists (defensive) or
    whose configured default platform is missing from the catalog —
    the latter would leave the description claiming a default that
    can't actually be selected.
    """
    by_id: dict[str, dict] = {e["id"]: e for e in entries}
    for spec in _UMBRELLA_ENTRIES:
        domain = spec["id"]
        if domain in by_id:
            continue
        default_qualified = f"{domain}.{spec['default_platform']}"
        default_entry = by_id.get(default_qualified)
        if default_entry is None:
            _LOGGER.warning(
                "Skipping %s umbrella entry: default platform %s not in catalog",
                domain,
                default_qualified,
            )
            continue
        platforms = sorted(cid.split(".", 1)[1] for cid in by_id if cid.startswith(f"{domain}."))
        platforms_csv = ", ".join(f"`{p}`" for p in platforms)
        description = (
            f"{spec['summary']}. When `{domain}:` is configured as a bare "
            f"mapping (no `- platform:` list — the legacy form), ESPHome "
            f"implicitly uses the `{spec['default_platform']}` platform. "
            f"Modern configs select a platform explicitly: available "
            f"platforms are {platforms_csv}."
        )
        umbrella: dict[str, Any] = {
            "id": domain,
            "name": spec["name"],
            "description": description,
            "category": spec["category"],
            "docs_url": spec["docs_url"],
        }
        if default_entry.get("image_url"):
            umbrella["image_url"] = default_entry["image_url"]
        entries.append(umbrella)
        _LOGGER.info(
            "Added umbrella entry %s (default: %s, platforms: %d)",
            domain,
            spec["default_platform"],
            len(platforms),
        )


def _stem_to_label(stem: str) -> str:
    """Recompute ``_resolve_name``'s fallback label for *stem*.

    Used to detect entries whose ``name`` came from the stem rather
    than a curated source — those are the ones we want to override
    with MDX titles.
    """
    name = stem.replace("_", " ").title()
    for k, v in _ACRONYM_NORMALISATIONS.items():
        name = re.sub(rf"\b{re.escape(k)}\b", v, name)
    return name


def _shared_docs_page_aliases(documented: Collection[str]) -> dict[str, str]:
    """
    Map undocumented target platforms to the documented component they auto-load.

    The LibreTiny chip families share ``libretiny``'s page this way.
    """
    out: dict[str, str] = {}
    for cid in sorted(_TARGET_PLATFORMS):
        if cid in documented:
            continue
        hits = [d for d in introspect_component(cid).get("auto_load") or [] if d in documented]
        if not hits:
            continue
        if len(hits) > 1:
            _LOGGER.warning(
                "%s auto-loads multiple documented components %s; using %s for docs",
                cid,
                hits,
                hits[0],
            )
        out[cid] = hits[0]
    return out


def _derive_docs_url(component_id: str) -> str:
    """Docs-site URL derived from *component_id*; existence is not checked."""
    return _docs_url_for_path(component_id.replace(".", "/", 1))


def _is_truncated_prefix(existing: str, full: str) -> bool:
    """Whether *existing* is a mid-sentence (no terminal .!?:) leading slice of *full*."""
    # A trailing ``:`` is a list-introducer ("One of:") whose options live in MDX
    # sub-bullets the extractor skips, so joining yields garbage — leave it.
    # Schema ``docs`` keep markdown (`` `code` ``, ``[links]``) that the MDX
    # ``full`` text has already flattened, so flatten the head too — else a
    # truncated head carrying any markup never matches its fuller MDX text.
    head = " ".join(_clean_description_text(existing).split())
    whole = " ".join(full.split())
    return (
        bool(head) and len(whole) > len(head) and whole.startswith(head) and head[-1] not in ".!?:"
    )


def _apply_field_descriptions(
    config_entries: list[dict],
    field_descriptions: dict[str, str],
    *,
    docs_url: str,
    _depth: int = 0,
) -> int:
    """Apply per-field descriptions to entries that lack them.

    Only acts at the top level of the component's config — the MDX's
    ``## Configuration variables`` bullet list is flat, so applying a
    matching key inside a nested entry would mis-attribute prose
    (e.g. ``esphome.name``'s description leaking onto
    ``esphome.areas[].name``). Nested entries can still pick up
    descriptions later via their own component's MDX page when
    relevant (e.g. ``ota.esphome``'s fields), via the per-component
    backfill loop in ``_backfill_descriptions_from_mdx``.
    """
    backfilled = 0
    fragment_url = f"{docs_url}#configuration-variables" if docs_url else ""
    for entry in config_entries:
        if _depth > 0:
            continue
        key = entry["key"]
        existing = (entry.get("description") or "").strip()
        text = field_descriptions.get(key)
        if text and (not existing or _is_truncated_prefix(existing, text)):
            entry["description"] = text
            backfilled += 1
            if fragment_url and not entry.get("help_link"):
                entry["help_link"] = fragment_url
        inner = entry.get("config_entries")
        if inner:
            backfilled += _apply_field_descriptions(
                inner, field_descriptions, docs_url=docs_url, _depth=_depth + 1
            )
    return backfilled


def _strip_mdx_frontmatter(text: str) -> str:
    """Drop a leading ``---`` YAML frontmatter block from an MDX page body."""
    return re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, count=1, flags=re.DOTALL)


def _docs_components_root() -> Path | None:
    """Resolve the docs clone's components content dir; None when unavailable."""
    docs_dir = _ensure_docs_repo()
    if docs_dir is None:
        return None
    root = docs_dir / "src" / "content" / "docs" / "components"
    return root if root.exists() else None


def _iter_component_mdx() -> Iterator[tuple[str, str, Path]]:
    """
    Yield ``(component_id, stem, mdx_path)`` for each per-component docs page.

    ``component_id`` follows the catalog convention — bare stem for a top-level
    page, ``<domain>.<stem>`` for a platform page; ``index`` pages and deeper
    nesting are skipped. Empty when the docs repo can't be resolved.
    """
    components_root = _docs_components_root()
    if components_root is None:
        return
    for mdx_path in components_root.rglob("*.mdx"):
        parts = mdx_path.relative_to(components_root).with_suffix("").parts
        if not parts or parts[-1] == "index":
            continue
        if len(parts) == 1:
            yield parts[0], parts[0], mdx_path
        elif len(parts) == 2:
            yield f"{parts[0]}.{parts[1]}", parts[1], mdx_path


def _index_by_id_and_stem[V](triples: Iterable[tuple[str, str, V]]) -> dict[str, V]:
    """
    Index by catalog id and bare stem; drop a stem whose pages disagree.

    A bare stem shared by two pages with different values is dropped rather
    than resolved by ``rglob`` walk order (non-deterministic). Exact
    catalog-id keys are always authoritative.
    """
    by_cid: dict[str, V] = {}
    stem_value: dict[str, V] = {}
    ambiguous: set[str] = set()
    for cid, stem, value in triples:
        by_cid[cid] = value
        if stem in stem_value:
            if stem_value[stem] != value:
                ambiguous.add(stem)
        else:
            stem_value[stem] = value
    out: dict[str, V] = dict(by_cid)
    for stem, value in stem_value.items():
        if stem not in ambiguous:
            out.setdefault(stem, value)
    return out


def _load_mdx_descriptions() -> dict[str, str]:
    """Walk the cached docs repo, return ``{component_id: description}``.

    Each per-component MDX page lives under
    ``src/content/docs/components/<domain>/<stem>.mdx`` (platform-
    providing components) or ``src/content/docs/components/<bare>.mdx``
    (everything else). The frontmatter ``description:`` field is the
    primary source — short, curated, written for catalog/preview use.
    Falls back to the first prose paragraph when the frontmatter
    description is missing.

    Caches the cloned docs repo in ``.cache/esphome.io/`` so re-runs
    don't refetch.
    """
    return _index_by_id_and_stem(
        (component_id, stem, text)
        for component_id, stem, mdx_path in _iter_component_mdx()
        if (text := _extract_mdx_description(mdx_path.read_text(encoding="utf-8")))
    )


def _components_with_own_docs_page() -> frozenset[str]:
    """Bare component ids that have a dedicated docs directory (``<stem>/index.mdx``).

    These are hubs documented on their own page (``lvgl``, ``audio_file``); used
    to tell a genuine page borrow from a single-platform component legitimately
    documented under its category (``sensor/adc128s102``).
    """
    root = _docs_components_root()
    if root is None:
        return frozenset()
    return frozenset(p.parent.name for p in root.glob("*/index.mdx"))


@cache
def _load_docs_page_index() -> dict[str, str]:
    """
    Map every real docs-site component-page path to its MDX text.

    ``<dir>/index.mdx`` maps to ``<dir>``; paths are extensionless,
    slash-joined, exact-case, no leading/trailing slash.
    """
    root = _docs_components_root()
    if root is None:
        raise SystemExit(
            "esphome.io docs clone unavailable — cannot validate docs_url; "
            "the catalog would ship links that may 404."
        )
    pages: dict[str, str] = {}
    for mdx_path in root.rglob("*.mdx"):
        parts = mdx_path.relative_to(root).with_suffix("").parts
        if parts[-1] == "index":
            parts = parts[:-1]
        if parts:
            pages["/".join(parts)] = mdx_path.read_text(encoding="utf-8")
    return pages


_DOCS_COMPONENTS_URL_RE = re.compile(r"https://(?:beta\.|next\.)?esphome\.io/components/([^#?]*)")


def _docs_page_path(url: str) -> str | None:
    """``/components/<path>`` extracted from a docs URL, sans anchor and slashes."""
    m = _DOCS_COMPONENTS_URL_RE.fullmatch(_strip_anchor(url))
    if not m:
        return None
    return m.group(1).strip("/")


def _iter_deduped_headings(body: str) -> Iterator[tuple[re.Match[str], str]]:
    """H2-H4 heading matches of a frontmatter-stripped body with docs-site ``-N`` slug dedup."""
    slug_seen: dict[str, int] = {}
    for m in _MDX_HEADING.finditer(body):
        base = _docs_site_slug(m.group("title").strip())
        n = slug_seen.get(base, 0)
        slug_seen[base] = n + 1
        yield m, base if n == 0 else f"{base}-{n}"


def _docs_site_slug(heading: str) -> str:
    """
    Mirror the docs site's heading ids: github-slugger after ``.`` → ``-``.

    github-slugger keeps letters, digits, ``-`` and ``_``, turns each space
    into a ``-`` (runs uncollapsed), and deletes everything else.
    """
    out: list[str] = []
    for ch in heading.replace("`", "").replace(".", "-").lower():
        if ch == " ":
            out.append("-")
        elif ch in "-_" or unicodedata.category(ch)[0] == "L" or (ch.isascii() and ch.isdigit()):
            out.append(ch)
    return "".join(out)


@cache
def _page_anchor_index(text: str) -> tuple[list[tuple[int, str]], frozenset[str]]:
    """
    In-order ``(position, slug)`` for a page's H2-H4 headings, plus explicit ids.

    Slugs use the docs site's own slugger; positions are offsets into the
    frontmatter-stripped body; explicit ids come from ``<span id>`` /
    ``<a id>`` tags.
    """
    body = _strip_mdx_frontmatter(text)
    headings = [(m.start(), slug) for m, slug in _iter_deduped_headings(body)]
    explicit = frozenset(re.findall(r'<(?:span|a)\s+id="([^"]+)"', body))
    return headings, explicit


@cache
def _page_anchor_set(text: str) -> frozenset[str]:
    """Every anchor a docs page exposes: deduped heading slugs plus explicit ids."""
    headings, explicit = _page_anchor_index(text)
    return frozenset(slug for _, slug in headings) | explicit


def _find_component_section(text: str, component_id: str) -> str | None:
    """Anchor slug of the section documenting *component_id* inside a docs page."""
    found = _find_component_section_kinded(text, component_id)
    return found[0] if found else None


def _find_component_section_kinded(text: str, component_id: str) -> tuple[str, bool] | None:
    """
    ``(slug, from_example)`` of the section documenting *component_id* inside a docs page.

    Matched on the first config example naming it (``- platform: <stem>``
    for a dotted id, a top-level ``<id>:`` key otherwise) → the nearest
    preceding heading's slug ("" when the example precedes every heading);
    else a heading whose slug equals the stem or its dashed form; else ``None``.
    """
    stem = component_id.split(".", 1)[-1]
    body = _strip_mdx_frontmatter(text)
    if "." in component_id:
        example = re.compile(rf"^\s*-\s+platform:\s+{re.escape(stem)}\s*$", re.MULTILINE)
    else:
        example = re.compile(rf"^{re.escape(component_id)}:\s*$", re.MULTILINE)
    headings, _ = _page_anchor_index(text)
    if m := example.search(body):
        preceding = [slug for start, slug in headings if start <= m.start()]
        return (preceding[-1] if preceding else ""), True
    names = {stem, stem.replace("_", "-")}
    for _, slug in headings:
        if slug in names:
            return slug, False
    return None


# A suffix missing here degrades gracefully: the resolver falls through to
# the content-match rescue, worst case shipping no link — never a dead one.
_VARIANT_SUFFIX_RE = re.compile(r"_(?:i2c|spi|uart)$")


def _docs_url_for_path(path: str) -> str:
    """Docs-site URL for a ``/components/`` page path."""
    return f"https://esphome.io/components/{path}"


def _docs_url_candidates(component_id: str) -> list[str]:
    """Candidate docs-page paths for *component_id*, narrowest first."""
    if "." in component_id:
        domain, stem = component_id.split(".", 1)
        paths = [f"{domain}/{stem}", f"{domain}/{_VARIANT_SUFFIX_RE.sub('', stem)}", stem]
    else:
        paths = [component_id, _VARIANT_SUFFIX_RE.sub("", component_id)]
    return list(dict.fromkeys(paths))


def _resolve_docs_url(
    existing: str, component_id: str, pages: Mapping[str, str]
) -> tuple[str, tuple[str, str] | None]:
    """
    Resolve a component's docs link against the real docs-page tree.

    Returns ``(docs_url, (page_path, section_slug) | None)``. An *existing*
    URL whose page exists is kept verbatim; otherwise candidates are tried
    narrowest-first — the id-derived path, its bus-variant-suffix-stripped
    form, a bare top-level ``<stem>`` page, a unique ``<domain>/<stem>``
    page in another domain, then a unique page whose content names the
    component (the returned section slug points there). No page → ``""``.
    """
    if existing:
        path = _docs_page_path(existing)
        if path and path in pages:
            return existing, None
    for path in _docs_url_candidates(component_id):
        if path in pages:
            return _docs_url_for_path(path), None
    stem = component_id.split(".", 1)[-1]
    cross = [p for p in pages if "/" in p and p.rsplit("/", 1)[1] == stem]
    if len(cross) == 1:
        return _docs_url_for_path(cross[0]), None
    if (found := _find_docs_page_by_content(component_id, pages)) is not None:
        path, slug = found
        return _docs_url_for_path(path), (path, slug) if slug else None
    return "", None


def _find_docs_page_by_content(
    component_id: str, pages: Mapping[str, str]
) -> tuple[str, str] | None:
    """
    Find the unique docs page whose content names *component_id*, with its section slug.

    A config-example match wins and carries the section slug; a component
    documented without one (a supported-platforms table row) matches on an
    inline ``<stem>`` code span with no slug. Section matches rank
    config-example pages above stem-heading pages, then narrow an ambiguous
    set to pages under the component's own domain directory; either scan
    bails unless exactly one page remains.
    """
    example_matches: list[tuple[str, str]] = []
    heading_matches: list[tuple[str, str]] = []
    for path, text in pages.items():
        found = _find_component_section_kinded(text, component_id)
        if found is None:
            continue
        slug, from_example = found
        (example_matches if from_example else heading_matches).append((path, slug))
    matches = example_matches or heading_matches
    if len(matches) > 1 and "." in component_id:
        domain = component_id.split(".", 1)[0]
        matches = [m for m in matches if m[0].split("/", 1)[0] == domain] or matches
    if len(matches) == 1:
        return matches[0]
    # Blockquote mentions are commentary about the component, not its docs.
    span = f"`{component_id.split('.', 1)[-1]}`"
    hits = [
        path
        for path, text in pages.items()
        if any(span in line and not line.lstrip().startswith(">") for line in text.splitlines())
    ]
    if len(hits) == 1:
        return hits[0], ""
    return None


def _load_mdx_titles() -> dict[str, str]:
    """Walk the cached docs repo, return ``{component_id: title}``.

    Each MDX page has a ``title:`` field in its frontmatter (e.g.
    "ESPHome OTA Updates"). Indexed by both the catalog id
    (``ota.esphome``) and the bare stem (``esphome``).
    """
    return _index_by_id_and_stem(
        (component_id, stem, title)
        for component_id, stem, mdx_path in _iter_component_mdx()
        if (title := _extract_mdx_title(mdx_path.read_text(encoding="utf-8")))
    )


# Frontmatter title matcher — same shape as the description matcher.
_FRONTMATTER_TITLE = re.compile(
    r'^title:\s*"([^"]+)"|^title:\s*\'([^\']+)\'|^title:\s*([^\n]+)$',
    re.MULTILINE,
)


def _extract_mdx_title(text: str) -> str:
    """Return the curated ``title:`` from an MDX frontmatter block."""
    front_end = text.find("---", 4) if text.startswith("---") else -1
    front = text[:front_end] if front_end > 0 else ""
    m = _FRONTMATTER_TITLE.search(front)
    if not m:
        return ""
    return next(g for g in m.groups() if g).strip()


def _load_mdx_field_descriptions() -> dict[str, dict[str, str]]:
    """Walk the cached docs repo, return ``{component_id: {field: desc}}``.

    Same lookup convention as ``_load_mdx_descriptions`` — keyed by
    catalog id (``ota.esphome``) and bare stem (``esphome``). The
    inner map is ``{field_key: cleaned_description}``.

    Used to fill in per-field descriptions for components whose schema
    entries lack a ``docs`` field — most visibly the OTA platforms.
    """
    return _index_by_id_and_stem(
        (component_id, stem, fields)
        for component_id, stem, mdx_path in _iter_component_mdx()
        if (fields := _extract_mdx_field_descriptions(mdx_path.read_text(encoding="utf-8")))
    )


# Top-level config-variable bullet line:
#   - **field_name** (*Optional*, type): Description text.
_CONFIG_VAR_LINE = re.compile(
    r"^- \*\*(?P<name>[A-Za-z_][A-Za-z0-9_]*)\*\*[^:\n]*?:\s*(?P<desc>.*)$",
)


def _parse_config_var_bullets(  # noqa: C901
    body: str, *, first_paragraph_only: bool = False
) -> dict[str, str]:
    """Parse a flat ``- **name** (...): ...`` bullet list into a field map.

    One description per top-level bullet, joining indented continuation
    prose, excluding nested sub-bullets (and their wrapped continuation
    lines), and stopping at block-quotes / sub-headings. With
    *first_paragraph_only*, a blank line after the first prose ends the
    field (drops trailing ``**Important:**`` notes).
    """
    descriptions: dict[str, str] = {}
    current_key: str | None = None
    current_parts: list[str] = []
    # Indent of the sub-bullet we're skipping, so its deeper-indented wrapped
    # continuation lines are skipped too; None when not inside one.
    sub_indent: int | None = None

    def commit() -> None:
        nonlocal current_key
        if current_key is None:
            return
        joined = " ".join(p for p in current_parts if p)
        cleaned = _ensure_terminal_period(_clean_description_text(joined).rstrip(" .,:"))
        if cleaned:
            descriptions[current_key] = cleaned

    for raw_line in body.splitlines():
        line = raw_line.rstrip()
        m = _CONFIG_VAR_LINE.match(line)
        if m:
            commit()
            current_key = m.group("name")
            current_parts = [m.group("desc").strip()] if m.group("desc").strip() else []
            sub_indent = None
            continue
        if current_key is None:
            continue
        stripped = line.strip()
        # A blank line ends the first paragraph when the caller wants only that.
        if not stripped:
            if first_paragraph_only and current_parts:
                commit()
                current_key = None
                current_parts = []
                sub_indent = None
            continue
        # Block-quotes / GitHub alerts and sub-headings end the field.
        if stripped.startswith((">", "#")):
            commit()
            current_key = None
            current_parts = []
            sub_indent = None
            continue
        # Sub-bullets describe sub-fields — skip, and remember their indent so
        # their wrapped continuation lines (indented deeper) are skipped too.
        # Only a genuinely nested (indented) bullet owns following prose; a
        # top-level bullet must not swallow the field's own continuation.
        if stripped.startswith(("- ", "* ", "+ ")):
            indent = len(line) - len(line.lstrip())
            sub_indent = indent if indent > 0 else None
            continue
        if sub_indent is not None:
            if len(line) - len(line.lstrip()) > sub_indent:
                continue
            # Back at the parent indent — a trailing paragraph, not sub-bullet prose.
            sub_indent = None
        current_parts.append(stripped)

    commit()
    return descriptions


def _extract_mdx_field_descriptions(text: str) -> dict[str, str]:
    """Parse the ``## Configuration variables`` section into a field map.

    Captures one description per top-level bullet — including
    continuation lines from indented prose, but excluding nested
    sub-bullets and stopping at sub-headings (``###`` action /
    trigger sections).
    """
    body = _strip_mdx_frontmatter(text)
    section_re = re.compile(
        r"^(?:##\s+Configuration variables\s*|Configuration variables:\s*)\n"
        r"(.*?)(?=^##\s|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = section_re.search(body)
    if not match:
        return {}
    return _parse_config_var_bullets(match.group(1))


_MDX_HEADING = re.compile(r"^(?P<hashes>#{2,4})\s+(?P<title>.*?)\s*$", re.MULTILINE)
_AUTOMATION_HEADING = re.compile(r"(?i)\b(?:trigger|action|condition)s?\b")
# Field names too generic to carry a section's identity: they recur under nearly
# every nested mapping, so a node whose only overlap with a section is these must
# NOT be matched (this is what keeps ``esphome.areas[].name`` off the top-level map).
_GENERIC_FIELD_NAMES = frozenset({"id", "name", "lambda", "action", "trigger_id", "platform"})
# Entry types that aren't leaf config fields — excluded from a node's field set
# for section matching (nested/map are containers matched on their own recursion).
_NONFIELD_ENTRY_TYPES = frozenset({"nested", "map", "divider", "label", "alert"})
# Match thresholds (see ``_match_section_to_node``): a section must share at least
# this many non-generic names and cover at least this fraction of both sides.
_MIN_SHARED_NONGENERIC = 2
_MIN_SECTION_COVERAGE = 0.5


def _enumerate_mdx_field_sections(text: str) -> list[dict]:
    """
    Every H2–H4 section of a docs page that carries a config-var bullet list.

    Each entry: ``{heading, slug, fields, is_automation}``. ``slug`` is
    de-duplicated in document order (``-1``, ``-2`` …) to mirror the docs site.
    ``is_automation`` marks sections under a Trigger/Action/Condition heading —
    their field sets can coincide with a config schema's, so they're excluded
    from matching rather than relying on field-set overlap to filter them.
    """
    body = _strip_mdx_frontmatter(text)
    # The shared iterator advances the dedup counter for every heading,
    # bullet-bearing or not — the docs site's slugger sees each rendered
    # heading, so a bulletless duplicate still shifts a later ``-N`` anchor.
    heads = list(_iter_deduped_headings(body))
    sections: list[dict] = []
    auto_stack: list[tuple[int, bool]] = []  # (level, is_automation) for ancestor headings
    for i, (m, slug) in enumerate(heads):
        level = len(m.group("hashes"))
        title = m.group("title").strip()
        while auto_stack and auto_stack[-1][0] >= level:
            auto_stack.pop()
        is_auto = bool(auto_stack and auto_stack[-1][1]) or bool(_AUTOMATION_HEADING.search(title))
        auto_stack.append((level, is_auto))
        start = m.end()
        end = heads[i + 1][0].start() if i + 1 < len(heads) else len(body)
        fields = _parse_config_var_bullets(body[start:end], first_paragraph_only=True)
        if not fields:
            continue
        sections.append(
            {"heading": title, "slug": slug, "fields": fields, "is_automation": is_auto}
        )
    return sections


def _load_mdx_field_sections() -> dict[str, list[dict]]:
    """Walk the cached docs repo, return ``{component_id: [section, ...]}``.

    Same id / stem keying as :func:`_load_mdx_field_descriptions`; feeds the
    nested field-description matcher.
    """
    return _index_by_id_and_stem(
        (component_id, stem, sections)
        for component_id, stem, mdx_path in _iter_component_mdx()
        if (sections := _enumerate_mdx_field_sections(mdx_path.read_text(encoding="utf-8")))
    )


def _match_section_to_node(
    children: set[str], missing: set[str], sections: list[dict]
) -> tuple[dict | None, dict[str, str]]:
    """
    Pick the docs section that documents a nested node and the descriptions to apply.

    A section is a candidate when its field set overlaps the node's children by
    at least two *non-generic* names and covers at least half of both the node's
    children and the section's own fields. The best candidate wins unless a
    lower-ranked one disagrees on a shared key's prose (ambiguous → skip). Returns
    ``(section, {key: description})`` limited to the node's still-missing children.
    """
    if not children:
        return None, {}
    candidates: list[tuple[int, float, dict]] = []
    for sec in sections:
        if sec["is_automation"]:
            continue
        shared = children & sec["fields"].keys()
        nongeneric = len(shared - _GENERIC_FIELD_NAMES)
        if nongeneric < _MIN_SHARED_NONGENERIC:
            continue
        node_cov = len(shared) / len(children)
        sec_cov = len(shared) / len(sec["fields"])
        if node_cov < _MIN_SECTION_COVERAGE or sec_cov < _MIN_SECTION_COVERAGE:
            continue
        candidates.append((nongeneric, node_cov + sec_cov, sec))
    if not candidates:
        return None, {}
    candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
    winner = candidates[0][2]
    # Ambiguity guard: a runner-up that disagrees on a shared key's prose means we
    # can't trust the pick — decline rather than risk mis-attribution.
    for _, _, other in candidates[1:]:
        for key in children & winner["fields"].keys() & other["fields"].keys():
            if winner["fields"][key] != other["fields"][key]:
                return None, {}
    apply = {k: winner["fields"][k] for k in missing & winner["fields"].keys()}
    return winner, apply


def _apply_nested_field_sections(
    config_entries: list[dict], sections: list[dict], *, docs_url: str
) -> int:
    """
    Backfill a nested node's field descriptions from the docs section documenting it.

    Each node (an entry with ``config_entries``) is matched to a section by
    field-set overlap and its still-empty leaf children are filled path-scoped.
    Top-level leaves stay owned by the flat ``_apply_field_descriptions``.
    """
    backfilled = 0
    for entry in config_entries:
        inner = entry.get("config_entries")
        if not inner:
            continue
        leaves = [c for c in inner if c.get("type") not in _NONFIELD_ENTRY_TYPES]
        names = {c["key"] for c in leaves}
        missing = {c["key"] for c in leaves if not (c.get("description") or "").strip()}
        if missing:
            section, apply = _match_section_to_node(names, missing, sections)
            if section:
                anchor = f"{docs_url}#{section['slug']}" if docs_url else ""
                for child in leaves:
                    text = apply.get(child["key"])
                    if not text:
                        continue
                    child["description"] = text
                    backfilled += 1
                    if anchor and not child.get("help_link"):
                        child["help_link"] = anchor
        backfilled += _apply_nested_field_sections(inner, sections, docs_url=docs_url)
    return backfilled


def _ensure_docs_repo() -> Path | None:
    """Clone or update the esphome.io repo (shallow). Returns its path."""
    return ensure_shallow_git_repo(
        _DOCS_REPO_URL,
        _CACHE_ROOT / _DOCS_CLONE_DIR,
        _DOCS_REPO_BRANCH,
        label="esphome.io",
        pull_timeout=60,
        clone_timeout=120,
        allow_existing_non_git=True,
    )


# Frontmatter description matcher — captures the value of the
# ``description:`` field at the start of the file. Handles both quoted
# and bare values.
_FRONTMATTER_DESCRIPTION = re.compile(
    r'^description:\s*"([^"]+)"|^description:\s*\'([^\']+)\'|^description:\s*([^\n]+)$',
    re.MULTILINE,
)


def _extract_mdx_description(text: str) -> str:
    """Return the curated description for a component MDX file.

    Tries the frontmatter ``description:`` field first; falls back to
    the first prose paragraph (after frontmatter, skipping JSX imports
    and HTML anchors) if frontmatter has no description.
    """
    front_end = text.find("---", 4) if text.startswith("---") else -1
    front = text[:front_end] if front_end > 0 else ""
    body = text[front_end + 3 :] if front_end > 0 else text

    m = _FRONTMATTER_DESCRIPTION.search(front)
    if m:
        value = next(g for g in m.groups() if g)
        cleaned = _clean_description_text(value.strip())
        if cleaned:
            return cleaned

    for paragraph in _prose_paragraphs(body):
        # Never surface residual JSX/HTML attribute markup.
        if "/>" in paragraph or "={" in paragraph:
            continue
        cleaned = _clean_description_text(paragraph)
        if cleaned:
            return cleaned
    return ""


def _prose_paragraphs(body: str) -> list[str]:
    """Split an MDX body into prose paragraphs, dropping import / JSX blocks.

    Skips whole multi-line elements (a wrapped ``<Figure … />`` and its
    attribute lines), not just the opening tag line.
    """
    paragraphs: list[str] = []
    current: list[str] = []
    in_jsx_block = False  # inside a wrapped element, e.g. a multi-line <Figure ... />
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if in_jsx_block:
            # ``/>`` and a bare ``>`` both end in ``>``; either closes the tag.
            if line.endswith(">"):
                in_jsx_block = False
            continue
        if line and not line.startswith(("import ", "<", ":::", "#", "```", "{")):
            current.append(line)
            continue
        if current:
            paragraphs.append(" ".join(current))
            current = []
        # A tag that opens here but doesn't close on this line starts a
        # multi-line element whose attribute lines must also be skipped.
        if line.startswith("<") and not line.endswith(">"):
            in_jsx_block = True
    if current:
        paragraphs.append(" ".join(current))
    return paragraphs


# Markdown link / inline-code stripping for description text.
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_BOLD_ITALIC_RE = re.compile(r"\*{1,3}([^*]+)\*{1,3}")


def _clean_description_text(text: str) -> str:
    """Flatten markdown markup so descriptions read as plain prose."""
    text = _MD_LINK_RE.sub(r"\1", text)
    text = _MD_INLINE_CODE_RE.sub(r"\1", text)
    text = _MD_BOLD_ITALIC_RE.sub(r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    # ESPHome docs use a few stock leading phrases that don't add info.
    for phrase in (
        "Instructions for setting up the ",
        "Instructions for setting up ",
        "Instructions for using the ",
        "Instructions for using ",
    ):
        if text.lower().startswith(phrase.lower()):
            text = text[len(phrase) :]
            text = text[:1].upper() + text[1:] if text else text
            break
    return text


def _ensure_terminal_period(text: str) -> str:
    """Append ``.`` unless *text* already ends in sentence-terminating punctuation."""
    if text and text[-1] not in ".!?":
        return text + "."
    return text


_CODE_LANG = (
    r"(?:yaml|yml|json|jsonc|c\+\+|cpp|c|python|py|bash|sh|shell|ini|toml|text|html|xml|cbp)"
)
# Optional prose that introduces a code example, shared by both fence patterns.
# The whitespace runs are atomic (``(?>\s*)``) so a run before an unterminated
# fence can't be re-partitioned into exponentially many ways (ReDoS guard).
_CODE_FENCE_INTRO = r"(?>\s*)(?:for example|examples?|e\.g\.)?(?>\s*):?(?>\s*)"
# A fenced code example: ```...``` (any body) or ``lang <body> ``. Only triple-fenced
# or language-tagged spans match. The ``\s+`` after the language token requires a real
# body, so inline ``code`` (double-backtick, no language) and an inline format-name
# reference like ``json`` are both preserved.
_CODE_FENCE_RE = re.compile(
    _CODE_FENCE_INTRO + r"(?:`{3,}.*?`{3,}|``\s*" + _CODE_LANG + r"\s+.*?``)",
    re.IGNORECASE | re.DOTALL,
)
# A trailing, unterminated fence whose body lived on excluded sub-lines.
_CODE_FENCE_TAIL_RE = re.compile(
    _CODE_FENCE_INTRO + r"(?:`{3,}|``\s*" + _CODE_LANG + r"\b)[^`]*$",
    re.IGNORECASE,
)
# A trailing sentence that is just a list-introducer ending in ``:`` (its options
# are sub-bullets the field extractor drops), or a bare "... one of." with no values.
_LIST_INTRO_COLON_RE = re.compile(
    r"(?:(?<=[.!?])\s+|^)"
    r"(?:can be|must be|one of|any of|choose from|possible values?|valid values?|either|select from)\b"
    r"[^.!?]{0,45}:\s*$",
    re.IGNORECASE,
)
_BARE_ONE_OF_RE = re.compile(r"(?:(?<=[.!?])\s+|^)[^.!?]*\bone of\s*\.?\s*$", re.IGNORECASE)
# Tail clean-up after a fence/introducer removal leaves stray spacing/punctuation.
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([.,;:])")
_REPEATED_TERMINATOR_RE = re.compile(r"([.!?])(?:\s*[.!?])+")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")


def _collapse_terminators(match: re.Match[str]) -> str:
    """Collapse a run of sentence terminators to one, but keep a literal ``...``."""
    run = match.group(0)
    return run if run == "..." else match.group(1)


def _tidy_description(text: str) -> str:
    """
    Strip leaked fenced-code examples and dangling list-introducers.

    Returns *text* unchanged when neither is present, so a real sentence
    that happens to end in ``:`` keeps its colon.
    """
    if not text:
        return text
    # Collapse whitespace runs first. Real descriptions are already single-spaced
    # (``clean_docs`` / the MDX parser normalize), so this is a no-op on them; it
    # also bounds the fence regexes to linear time on a pathological long whitespace
    # run (a multi-line unterminated fence under ``re.DOTALL``), which the atomic
    # groups alone leave quadratic. A clean description is still returned verbatim
    # via the ``changed`` guard below.
    working = _MULTI_SPACE_RE.sub(" ", text)
    tidied = _CODE_FENCE_RE.sub("", working)
    tidied = _CODE_FENCE_TAIL_RE.sub("", tidied)
    changed = tidied != working
    prev: str | None = None
    while prev != tidied:
        prev = tidied
        stripped = _LIST_INTRO_COLON_RE.sub("", tidied)
        stripped = _BARE_ONE_OF_RE.sub("", stripped)
        if stripped != tidied:
            changed = True
        tidied = stripped.rstrip()
    if not changed:
        return text
    tidied = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", tidied)
    tidied = _REPEATED_TERMINATOR_RE.sub(_collapse_terminators, tidied)
    tidied = _MULTI_SPACE_RE.sub(" ", tidied).strip().rstrip(",;:-").strip()
    tidied = _ensure_terminal_period(tidied)
    return tidied or text


def _tidy_all_descriptions(node: object) -> int:
    """Run ``_tidy_description`` over every ``description`` in the catalog tree."""
    count = 0
    if isinstance(node, dict):
        desc = node.get("description")
        if isinstance(desc, str):
            tidied = _tidy_description(desc)
            if tidied != desc:
                node["description"] = tidied
                count += 1
        for value in node.values():
            count += _tidy_all_descriptions(value)
    elif isinstance(node, list):
        for item in node:
            count += _tidy_all_descriptions(item)
    return count


def load_image_map() -> dict[str, str]:
    """Parse the docs ``components/index.mdx`` for image URLs.

    The index page renders a tiled list of components where each entry
    is a JSX-array literal:

        ["Name", "/components/<category>/<id>/", "<image>.svg", ...]

    We match those rows and produce a ``component_id -> image_url`` map
    where ``component_id`` matches our catalog ids (qualified with
    ``<domain>.<id>`` for platform-providing components). A ``badge:<Name>``
    image maps to the site's generated badge SVG; an image file listed for
    the same id outranks it.

    Cached under ``.cache/`` for ``_DOCS_INDEX_MAX_AGE`` — the index gains
    rows between releases, so a bare exists() cache silently dropped
    ``image_url`` for newer components (#2053). No ImagesMap if the docs
    file can't be fetched and no cached copy exists — image_url stays
    empty for every component.
    """
    cache_file = _CACHE_ROOT / _DOCS_INDEX_CACHE_NAME
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    stale = (
        not cache_file.exists() or time.time() - cache_file.stat().st_mtime > _DOCS_INDEX_MAX_AGE
    )
    if stale:
        try:
            cache_file.write_bytes(_http_get(_DOCS_INDEX_URL))
        except Exception:
            if not cache_file.exists():
                _LOGGER.warning(
                    "Could not fetch docs index page — image URLs will be empty",
                )
                return {}
            _LOGGER.warning(
                "Could not refresh docs index page — using the stale cached copy",
            )

    text = cache_file.read_text(errors="ignore")
    pattern = re.compile(
        r'\["([^"]+)",\s*"(/components/[^"]+)",\s*"([^"]+)"',
    )
    out: dict[str, str] = {}
    badge_keys: set[str] = set()
    for _name, path, image in pattern.findall(text):
        # Path examples:
        #   /components/wifi/         -> "wifi"
        #   /components/sensor/dht/   -> "sensor.dht"
        #   /components/sensor/       -> "sensor" (the domain page itself)
        parts = [p for p in path.strip("/").split("/")[1:] if p]
        if not parts:
            continue
        component_id = f"{parts[0]}.{parts[1]}" if len(parts) >= 2 else parts[0]
        url, is_badge = _docs_image_url(image)
        _record_docs_image(out, badge_keys, component_id, url, is_badge)
        # Also store under the bare stem when only one platform exists,
        # so lookups by either id work.
        if len(parts) >= 2:
            _record_docs_image(out, badge_keys, parts[1], url, is_badge)
    _LOGGER.info("Image map built: %d components", len(out))
    return out


# Common components whose docs-index image has shipped for years. Any of
# them missing from the map means the index fetch failed or its format
# drifted, not an upstream image removal — emitting anyway strips
# ``image_url`` catalog-wide (#1911 shipped that way).
_IMAGE_MAP_SENTINELS = ("wifi", "i2c", "sensor.dht")


def _docs_image_url(image: str) -> tuple[str, bool]:
    """Public URL of a docs-index image value, and whether it is a badge."""
    if image.startswith(_DOCS_BADGE_IMAGE_PREFIX):
        name = image.removeprefix(_DOCS_BADGE_IMAGE_PREFIX).lower()
        return f"{_IMAGE_BASE_URL}{_DOCS_BADGE_IMAGE_DIR}{name}.svg", True
    return _IMAGE_BASE_URL + image, False


def _record_docs_image(
    out: dict[str, str], badge_keys: set[str], key: str, url: str, is_badge: bool
) -> None:
    """Keep the first image for *key*; a badge yields to a later image file."""
    if key in out and (is_badge or key not in badge_keys):
        return
    out[key] = url
    if is_badge:
        badge_keys.add(key)
    else:
        badge_keys.discard(key)


def _require_image_map(image_map: dict[str, str]) -> None:
    """Fail the sync loudly when the docs image map lacks a sentinel component."""
    missing = [cid for cid in _IMAGE_MAP_SENTINELS if cid not in image_map]
    if missing:
        raise SystemExit(
            f"Docs image map is missing {missing} — the components/index.mdx fetch "
            "failed or its format drifted. Fix the fetch (or update "
            "_IMAGE_MAP_SENTINELS if the docs page really dropped these) and re-run."
        )


def build_entries_from_file(
    path: Path,
    index: SchemaIndex,
    schema_dir: Path,
    image_map: dict[str, str],
) -> list[dict]:
    """Build one or more catalog entries from a single schema JSON file."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: list[dict] = []
    for top_key, section in raw.items():
        if top_key in _HIDDEN_TOP_LEVEL:
            continue
        if not isinstance(section, dict) or section.get("alias_of"):
            continue
        entry = build_component_entry(top_key, section, index, schema_dir, image_map)
        if entry is not None:
            out.append(entry)
    return out


def _assemble_dependencies(
    meta: dict[str, Any],
    config_entries: list[dict[str, Any]],
    domain: str,
    stem: str,
    top_key: str,
) -> list[str]:
    """
    Merge a component's catalog ``dependencies`` in priority order.

    Schema DEPENDENCIES, own-hub use_id ref, referenced buses, AUTO_LOAD
    closure deps; transport-implicit deps drop last.
    """
    dependencies = list(meta.get("dependencies") or [])
    if domain and stem not in dependencies and _references_own_hub(config_entries, stem):
        dependencies.append(stem)
    for bus in sorted(_referenced_buses(config_entries)):
        if bus not in dependencies:
            dependencies.append(bus)
    for dep in _auto_loaded_dependencies(domain, stem if domain else top_key):
        if dep not in dependencies:
            dependencies.append(dep)
    implicit = _implicit_dependencies()
    if implicit:
        dependencies = [d for d in dependencies if d not in implicit]
    return dependencies


def _prune_alternative_platform_deps(dependencies: list[str], meta: dict[str, Any]) -> list[str]:
    """
    Drop closure platform deps naming several platforms.

    A callable ``AUTO_LOAD`` resolved without a target platform unions its
    per-platform arms, so their platform deps are alternatives, not
    conjunctive requirements; schema-direct platform deps stay. The unpruned
    list still feeds ``_platform_arm_alternatives`` so the arms count.
    """
    platforms = {normalize_platform(dep) for dep in dependencies if dep in _TARGET_PLATFORMS}
    if len(platforms) <= 1:
        return dependencies
    direct = {dep for dep in meta.get("dependencies") or [] if dep in _TARGET_PLATFORMS}
    return [dep for dep in dependencies if dep not in _TARGET_PLATFORMS or dep in direct]


def _platform_arm_alternatives(
    domain: str, stem_or_key: str, dependencies: list[str]
) -> list[str] | None:
    """
    Supported chips for a component whose deps name several platforms.

    Re-resolves the ``AUTO_LOAD`` closure once per target chip; a chip is
    supported when its arm's platform deps name no other chip. ``None``
    when the deps name at most one platform, or no chip qualifies.
    """
    named = {normalize_platform(dep) for dep in dependencies if dep in _TARGET_PLATFORMS}
    if len(named) <= 1:
        return None
    admitted = [
        chip
        for chip in sorted(_target_platform_names() - {"libretiny"})
        if {
            normalize_platform(dep)
            for dep in _auto_loaded_dependencies(domain, stem_or_key, chip)
            if dep in _TARGET_PLATFORMS
        }
        <= {chip}
    ]
    return admitted or None


def build_component_entry(
    top_key: str,
    section: dict,
    index: SchemaIndex,
    schema_dir: Path,
    image_map: dict[str, str],
) -> dict | None:
    """Convert one ``<id>.json`` top-level entry to our catalog shape.

    The schema's qualifier order is ``<stem>.<domain>`` (e.g.
    ``dht.sensor``). We surface ids as ``<domain>.<stem>`` to match the
    rest of our codebase.

    Returns None for entries that don't represent a user-facing
    component: bare platform-domain headers (``sensor``, ``switch``)
    and schema-only entries (``bme280_base``, ``as3935`` hub) without
    their own ``CONFIG_SCHEMA``.
    """
    if not _has_config_schema(section):
        return None

    domain, stem = _split_qualified_key(top_key)
    if domain in _PLATFORM_DOMAINS:
        category = domain
        component_id = f"{domain}.{stem}"
    elif top_key in _PLATFORM_DOMAINS:
        # The bare platform domain itself (sensor:, switch:, ...) — not
        # a user-facing component. Skip.
        return None
    else:
        category = _infer_misc_category(top_key)
        component_id = top_key

    config_entries = _extract_config_entries(
        section,
        schema_dir=schema_dir,
        component_id=component_id,
    )

    meta = _lookup_index_meta(component_id, top_key, index)
    docs = clean_docs(meta.get("docs"))
    dependencies = _assemble_dependencies(meta, config_entries, domain, stem, top_key)

    # Narrow esphome introspection — adds multi_conf, platform_defaults,
    # supported_platforms, and refined types (boolean/float/...) the
    # schema bundle doesn't surface. No-ops when esphome isn't
    # importable.
    introspection = introspect_component(stem if domain else top_key)
    _apply_platform_defaults(config_entries, introspection.get("platform_defaults") or {})
    _apply_platform_constraints(config_entries, introspection.get("platform_constraints") or {})
    field_ranges = introspection.get("field_ranges") or {}
    refined_types = introspection.get("refined_types") or {}
    if domain:
        # Platform build: drop hub-derived signals that bleed onto a
        # platform field this domain redefines (e.g. the modbus_controller
        # item ``address``). Hub builds keep them.
        bleed = (introspection.get("field_range_bleed_keys") or {}).get(domain, {})
        field_ranges = _shed_range_bleed(field_ranges, bleed)
        refined_bleed = (introspection.get("refined_bleed_keys") or {}).get(domain, {})
        refined_types = _shed_refined_bleed(refined_types, refined_bleed)
    # Refined types first: the range gate reads the entry's final type,
    # and a field promoted to float_with_unit must keep its bounds.
    _apply_refined_types(config_entries, refined_types, component_id)
    _apply_field_ranges(config_entries, field_ranges, component_id)
    _apply_component_gates(config_entries, introspection.get("component_gates") or {})
    _apply_model_variance(
        config_entries, (introspection.get("model_variance") or {}).get(domain), component_id
    )
    _apply_typed_defaults(config_entries, introspection.get("typed_defaults") or {})
    _apply_inclusive_groups(config_entries, introspection.get("inclusive_groups") or {})
    _apply_list_fields(config_entries, introspection.get("list_fields") or {})
    _apply_exclusive_group(
        config_entries, introspection.get("registry_members") or {}, component_id
    )
    _apply_pin_constraints(
        config_entries,
        _collect_pin_constraints(_get_esphome_loader(), domain, stem, top_key),
    )
    bus_constraints = _collect_bus_constraints(_get_esphome_loader(), domain, stem, top_key)
    _apply_curated_bus_constraints(component_id, bus_constraints)
    _apply_unit_of_measurement_options(config_entries)
    _apply_board_options(component_id, config_entries)
    _apply_logger_uart_options(component_id, config_entries)
    _apply_psram_options(component_id, config_entries)
    _apply_esp32_options(component_id, config_entries)
    _promote_multi_value_keys(config_entries)
    _promote_template_controls(component_id, config_entries)

    implicit_frameworks, supported_platforms = _apply_framework_constraints(
        dependencies,
        (introspection.get("root_frameworks") or {}).get(domain),
        _platform_arm_alternatives(domain, stem if domain else top_key, dependencies)
        or _derive_supported_platforms(stem if domain else top_key, dependencies, introspection),
        component_id=component_id,
    )
    component = {
        "id": component_id,
        "name": _resolve_name(component_id, stem, docs.name),
        "description": docs.text,
        "category": category,
        "docs_url": _strip_anchor(docs.url or ""),
        "image_url": image_map.get(component_id) or image_map.get(stem) or "",
        "dependencies": [
            dep
            for dep in _prune_alternative_platform_deps(dependencies, meta)
            if dep not in implicit_frameworks
        ],
        "multi_conf": (
            introspection.get("multi_conf", False) or component_id in _LIST_SCHEMA_MULTI_CONF
        ),
        "bus_constraints": bus_constraints,
        "supported_platforms": supported_platforms,
        # Resolved against referenced classes in ``build_catalog``; the
        # raw class→path map is stashed under ``_impl_class_paths`` until then.
        "provides": [],
        "config_entries": config_entries,
    }
    component["_impl_class_paths"] = _implemented_classes(section, schema_dir)
    component.update(_id_class_scratch(section, component["_impl_class_paths"]))
    # Kept out of ``docs_url`` so segment-parsing passes never see a
    # fragment; ``_attach_docs_anchors`` restores it where it helps.
    if docs.url and "#" in docs.url:
        component["_docs_anchor_seealso"] = docs.url.split("#", 1)[1]
    # Required-groups straddle the component root (path ``()``) and
    # nested ``NESTED`` entries; the applier needs the whole
    # component dict to stamp both locations.
    _apply_required_groups(component, introspection.get("required_groups") or {})
    # Constraint-hint annotation is deferred to ``build_catalog`` — it must
    # run after the MDX backfill, whose fill targets only description-less
    # fields; a hint stamped here would block the prose and its help_link.
    _apply_ethernet_platform_split(component)
    return component


# ---------------------------------------------------------------------------
# Schema → ConfigEntry conversion
# ---------------------------------------------------------------------------


def _scalar_type_for_extends_ref(ref: str) -> str | None:
    """Return the scalar entry type *ref* names, or None for mapping refs.

    Centralises the heuristic that decides whether a schema's
    ``extends: ["core.X"]`` reference resolves to a scalar primitive
    (time period, float, integer, lambda body) or to a sibling mapping
    schema (``sensor.DELTA_SCHEMA`` etc.) — used both at field-level
    (``_convert_field``) and at registry-entry-level
    (``_is_scalar_extends_schema``).
    """
    if "time_period" in ref:
        return "time_period"
    if ref.endswith((".positive_float", ".float_")):
        return "float"
    if "positive_int" in ref or ref.endswith(".int_"):
        return "integer"
    if "returning_lambda" in ref:
        return "lambda"
    return None


# ESPHome's precision word -> finest accepted unit. The word ends a bundle ref
# (``core.positive_time_period_<word>``) and names the live check
# (``cv.time_period_in_<word>_``).
_DURATION_UNIT_BY_PRECISION: dict[str, str] = {
    "nanoseconds": "ns",
    "microseconds": "us",
    "milliseconds": "ms",
    "seconds": "s",
    "minutes": "min",
}


def _duration_min_unit_for_extends_ref(ref: str) -> str | None:
    """Return the finest unit a time-period *ref* accepts, or None when it names no precision."""
    if "time_period" not in ref:
        return None
    return _DURATION_UNIT_BY_PRECISION.get(ref.rsplit("_", 1)[-1])


def _duration_min_unit_for_schema(schema: dict | None) -> str | None:
    """Return the finest unit a scalar time-period *schema* accepts, from its ``extends``."""
    for ref in (schema or {}).get("extends") or []:
        if (unit := _duration_min_unit_for_extends_ref(ref)) is not None:
            return unit
    return None


def _extract_config_entries(
    section: dict,
    *,
    schema_dir: Path,
    component_id: str = "",
) -> list[dict]:
    """Walk ``schemas.CONFIG_SCHEMA`` and produce our ConfigEntry list.

    Resolves ``extends`` references inline so the entry list reflects
    the merged schema the user will see (e.g. ``dht.sensor.humidity``
    inherits the base ``sensor._SENSOR_SCHEMA`` fields). The
    ``component_id`` is used to filter ``_SKIP_COMPONENT_FIELDS`` at the
    top level only — nested fields with the same name are unaffected.
    """
    config_schema = _config_schema(section)
    typed_node = _typed_node(config_schema, schema_dir)
    if typed_node is not None:
        entries = _build_typed_config_entries(typed_node, schema_dir, component_id=component_id)
    else:
        schema = config_schema.get("schema") or {}
        if not schema:
            return []
        entries = _convert_config_vars(schema, schema_dir, component_id=component_id)
    # Apply the visibility-cascade rule once at the top of the
    # tree: a stricter parent forces all descendants at-least
    # as strict. ``YAML_ONLY`` > ``ADVANCED`` > no setting. The
    # cascade is at-the-top so nested-NESTED structures get the
    # full chain of ancestors considered without recursive
    # bookkeeping inside ``_convert_field``.
    _apply_visibility_cascade(entries, parent_advanced=False, parent_yaml_only=False)
    return entries


def _apply_visibility_cascade(
    entries: list[dict],
    *,
    parent_advanced: bool,
    parent_yaml_only: bool,
) -> None:
    """In-place push parent strictness onto descendants.

    ``YAML_ONLY`` (mapped to ``hidden=True``) is strictly stronger
    than ``ADVANCED`` (``advanced=True``), which is strictly
    stronger than the un-marked default. A child can declare its
    own setting independently — but the child's *effective*
    setting after this pass is ``max(parent_chain, self)``.

    The rationale is UX: if a parent block is "advanced", every
    field inside it is at-least advanced (otherwise the disclosure
    is leaky — you'd hide the parent header but render a child on
    the main form). Same one level deeper for ``YAML_ONLY`` — a
    block hidden from the editor must hide every descendant or
    the user gets a half-rendered control with no way to set the
    surrounding context.
    """
    for entry in entries:
        own_advanced = entry.get("advanced", False)
        own_hidden = entry.get("hidden", False)
        # Strictness ordering: ``YAML_ONLY`` (``hidden=True``) is
        # strictly stronger than ``ADVANCED`` (``advanced=True``).
        # Apply that locally first — a self-hidden entry is also
        # implicitly advanced — then OR with the parent's
        # strictness so the cascade pushes both flags down.
        entry["advanced"] = own_advanced or own_hidden or parent_advanced or parent_yaml_only
        entry["hidden"] = own_hidden or parent_yaml_only
        # Recurse into NESTED groups, MAP value templates, and any
        # other shape that carries inner ``config_entries``. The
        # child's effective state becomes the parent state for the
        # next level.
        inner = entry.get("config_entries")
        if isinstance(inner, list):
            _apply_visibility_cascade(
                inner,
                parent_advanced=entry["advanced"],
                parent_yaml_only=entry["hidden"],
            )


def _promote_template_controls(component_id: str, entries: list[dict]) -> None:
    """
    Surface a ``*.template`` entity's primary fields on the main form.

    A template entity (``switch.template`` / ``cover.template`` / …) only
    works once its primary fields are set: ``lambda`` (its value source) and
    the control fields ``optimistic`` / the ``*_action`` handlers. ESPHome
    marks them optional because they are *conditionally* required (you need a
    lambda and/or optimistic and/or the actions, else the entity does nothing),
    which the schema can't express, so ``_classify_advanced`` defaults them to
    advanced. Force them core so the user isn't sent hunting under "Show
    advanced" for effectively-required fields (#1324). Scoped to ``.template``
    ids so it can't promote, e.g., ``climate.thermostat``'s many optional
    ``fan_mode_*_action`` handlers.
    """
    if not component_id.endswith(_TEMPLATE_ID_SUFFIX):
        return
    for entry in entries:
        key = entry.get("key", "")
        if key in (_OPTIMISTIC_KEY, _LAMBDA_KEY) or key.endswith(_ACTION_KEY_SUFFIX):
            entry["advanced"] = False


def _merge_extends_config_vars(
    schema_node: dict, schema_dir: Path, _seen_refs: frozenset[str] = frozenset()
) -> tuple[dict[str, Any], dict[str, str]]:
    """
    Deep-merge a schema node's ``extends`` ancestry with its local config_vars.

    Returns the merged fields plus a map from each key drawn exclusively
    from the ancestry to the ref it resolved through, so the caller can
    scope cycle-breaking per ref; a locally-overridden key counts as
    local. A key several refs provide is attributed to the last, matching
    the merge's last-wins resolution.

    Per-field, not whole-field: a partial override like ``{"default": "x"}``
    keeps the base's inherited ``type`` / enum / docs. Values are usually field
    dicts; a malformed schema can carry a non-dict, hence ``dict[str, Any]``.

    ``_seen_refs`` carries the ``extends`` targets already being expanded up the
    convert stack; a ref in it is skipped to break self-referential cycles
    (lvgl widgets extend ``lvgl.WIDGET_TYPES``, which contains a widget list).
    """
    config_vars = dict(schema_node.get("config_vars") or {})
    extended: dict[str, dict] = {}
    origin_ref: dict[str, str] = {}
    for ref in schema_node.get("extends") or []:
        # A scalar primitive (``core.positive_time_period_*``) is a value, not
        # a mapping base: its dict-form unit keys are not fields of the host.
        if ref in _seen_refs or _scalar_type_for_extends_ref(ref) is not None:
            continue
        resolved = _resolve_extends(ref, schema_dir)
        extended.update(resolved)
        origin_ref.update(dict.fromkeys(resolved, ref))
    merged: dict[str, Any] = {}
    for key in {*extended, *config_vars}:
        merged[key] = _overlay_field(extended.get(key), config_vars.get(key))
    return merged, {key: ref for key, ref in origin_ref.items() if key not in config_vars}


def _drop_opaque_key(component_id: str, key: str, raw: dict | None) -> bool:
    """
    Drop a stringified-object key, recording unacknowledged ones for the canary.

    Two dumper spellings: the leaked repr (``<function ... at 0x...>``,
    or one embedded in a larger key) and the normalized ``string``
    placeholder carrying the validator in ``key_type``
    (esphome/esphome#18218).
    """
    if (key.startswith("<") and key.endswith(">")) or _REPR_ADDRESS_RE.search(key):
        match = _REPR_KEY_RE.match(key)
        if match is None or match.group(1) not in _HANDLED_WILDCARD_KEYS:
            _UNHANDLED_REPR_KEYS.add((component_id, key))
        return True
    if key == "string" and isinstance(raw, dict) and "key_type" in raw:
        if raw["key_type"] not in _HANDLED_WILDCARD_KEYS:
            _UNHANDLED_REPR_KEYS.add((component_id, f"string[key_type={raw['key_type']}]"))
        return True
    return False


def _convert_config_vars(
    schema_node: dict,
    schema_dir: Path,
    *,
    component_id: str = "",
    _seen_refs: frozenset[str] = frozenset(),
) -> list[dict]:
    """
    Convert a ``schema`` node (config_vars + extends) to a list of entries.

    ``_seen_refs`` is threaded to break self-referential ``extends`` cycles; see
    :func:`_merge_extends_config_vars`.
    """
    merged, inherited_ref = _merge_extends_config_vars(schema_node, schema_dir, _seen_refs)

    out: list[dict] = []
    for key, raw in merged.items():
        if key in _SKIP_KEYS:
            continue
        if _drop_opaque_key(component_id, key, raw):
            continue
        if (component_id, key) in _SKIP_COMPONENT_FIELDS:
            continue
        # ``on_*`` keys are inline automation triggers wired in the
        # automation editor, not the component form — skip them here.
        if is_trigger_key(key):
            continue
        # Some fields hide a typed_schema behind a custom validator, so the
        # bundle carries only a bare string; merge the real node over the
        # bundle's so the recovered shape wins but the bundle's auxiliary
        # keys (docs, help link) survive (font.file).
        recovered = _RAW_NODE_OVERRIDES.get((component_id, key))
        field_raw = {**(raw or {}), **recovered} if recovered is not None else (raw or {})
        # A ref is a cycle only within its own expansion subtree: an
        # inherited field carries just the ref it resolved through, so a
        # sibling ref on the same node stays expandable beneath it and a
        # *local* field re-extending the same ref is legitimate reuse
        # (combination's kalman ``std_dev`` re-extends the sensor schema
        # its platform root also extends).
        ref = inherited_ref.get(key)
        entry = _convert_field(
            key,
            field_raw,
            schema_dir,
            _seen_refs=_seen_refs if ref is None else _seen_refs | {ref},
        )
        if entry is None:
            continue
        # Per-(component, field) overrides patch up entries the schema
        # generator couldn't model (e.g. ``api.encryption``). Deep-copy
        # so downstream apply-* passes can mutate ``config_entries``
        # in place without leaking the change back into the static
        # ``_FIELD_OVERRIDES`` dict (and across components when two
        # entries share a shape, like ``uart.debug`` / ``ble_nus.debug``).
        override = _FIELD_OVERRIDES.get((component_id, key))
        if override is not None:
            entry = {**entry, **copy.deepcopy(override)}
        out.append(entry)
    return _sort_entries(out)


@cache
def _lookup_schema_ref(ref: str, schema_dir: Path) -> dict | None:
    """Resolve an ``extends`` reference to its target schema body.

    Cached: the same ref resolves identically within a sync run (one schema
    version), and the typed-node / extends passes resolve hot bases like
    ``core.ENTITY_BASE_SCHEMA`` hundreds of times. Callers must treat the
    result as read-only.

    *ref* is shaped ``<domain>.<schema_name>`` — e.g.
    ``sensor._SENSOR_SCHEMA``, ``switch.SWITCH_ACTION_SCHEMA``. Returns the
    referenced schema's body dict (the ``{maybe?, schema, type}`` node), or
    ``None`` when the reference can't be located.

    ``<domain>`` may itself be dotted (a platform sub-namespace):
    ``speaker.media_player.PIPELINE_SCHEMA`` is keyed bare as
    ``PIPELINE_SCHEMA`` under the ``speaker.media_player`` top-level key.
    Resolve by the last segment, preferring the entry whose key matches the
    full dotted domain.

    ``<file_name>.json`` is the obvious lookup, but a few shared scopes are
    housed in ``esphome.json`` under a top-level key matching their ref prefix
    — most importantly ``core``, which holds ``ENTITY_BASE_SCHEMA`` (the
    inheritance source for the entity-level ``name`` / ``icon`` / ``internal``
    / ``disabled_by_default`` / ``entity_category`` fields). Without the
    esphome.json fallback those fields silently disappear from every
    entity-platform component (binary_sensor.gpio, output.gpio, sensor.aht10,
    ...).
    """
    parts = ref.split(".")
    if len(parts) < 2:
        return None
    file_name = parts[0]
    domain = ".".join(parts[:-1])
    schema_name = parts[-1]

    for path in (schema_dir / f"{file_name}.json", schema_dir / "esphome.json"):
        if not path.exists():
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        # Exact dotted-domain key first; the fallback then matches the bare
        # schema name across all entries (the long-standing 2-segment
        # behaviour) — intentionally name-only, don't re-narrow it.
        exact = raw.get(domain)
        if isinstance(exact, dict) and schema_name in (exact.get("schemas") or {}):
            return exact["schemas"][schema_name]
        for top_value in raw.values():
            if not isinstance(top_value, dict):
                continue
            schemas = top_value.get("schemas") or {}
            if schema_name in schemas:
                return schemas[schema_name]
    return None


def _overlay_field(base: Any, local: Any) -> Any:
    """Merge a local field over its inherited one key by key; a missing side yields the other."""
    if isinstance(base, dict) and isinstance(local, dict):
        return {**base, **local}
    return local if local is not None else base or {}


def _resolve_extends(ref: str, schema_dir: Path) -> dict[str, dict]:
    """Return *ref*'s config_vars with its whole ancestry merged per field."""
    target = _lookup_schema_ref(ref, schema_dir)
    if target is None:
        return {}
    schema_node = target.get("schema") or {}
    inherited: dict[str, dict] = {}
    for sub in schema_node.get("extends") or []:
        for k, v in _resolve_extends(sub, schema_dir).items():
            inherited.setdefault(k, v)
    inner: dict[str, dict] = {}
    for k, v in (schema_node.get("config_vars") or {}).items():
        base = inherited.get(k)
        inner[k] = _overlay_field(base, v)
    for k, v in inherited.items():
        inner.setdefault(k, v)
    return inner


def _resolve_extends_maybe(ref: str, schema_dir: Path) -> str | None:
    """Return the ``maybe_simple_value`` key declared on an extended schema.

    Single-id actions wrap their schema with ``maybe_simple_id`` via a shared
    base (e.g. ``switch.SWITCH_ACTION_SCHEMA``), so the ``maybe`` field lives on
    the base's body rather than the action body. Recurse through nested
    ``extends`` so an inherited shorthand surfaces regardless of depth.
    """
    target = _lookup_schema_ref(ref, schema_dir)
    if target is None:
        return None
    maybe = target.get(_SCHEMA_MAYBE_FIELD)
    if isinstance(maybe, str):
        return maybe
    schema_node = target.get("schema")
    if not isinstance(schema_node, dict):
        return None
    for sub in schema_node.get("extends") or []:
        inherited = _resolve_extends_maybe(sub, schema_dir)
        if inherited is not None:
            return inherited
    return None


def _is_list_only_wrapper(inner_schema: Any, schema_dir: Path) -> bool:
    """Return whether an extends-only wrapper's bases carry no fields and mark a list."""
    if not isinstance(inner_schema, dict) or inner_schema.get("config_vars"):
        return False
    is_list = False
    for ref in inner_schema.get("extends") or []:
        if _scalar_type_for_extends_ref(ref) is not None:
            return False
        target = _lookup_schema_ref(ref, schema_dir)
        if (
            not isinstance(target, dict)
            or "key_type" in target
            or _is_typed_node(target.get("schema"))
            or _resolve_extends(ref, schema_dir)
        ):
            return False
        is_list = is_list or bool(target.get("is_list"))
    return is_list


def _extends_map_schema(inner_schema: Any, schema_dir: Path) -> dict | None:
    """Return the base's schema node when an extends-only wrapper references a user-keyed map."""
    if not isinstance(inner_schema, dict) or inner_schema.get("config_vars"):
        return None
    map_schema: dict | None = None
    other_refs: list[str] = []
    for ref in inner_schema.get("extends") or []:
        target = _lookup_schema_ref(ref, schema_dir)
        if not isinstance(target, dict):
            # An unlocatable base may carry fields; never collapse over it.
            return None
        schema_node = target.get("schema")
        if "key_type" in target and isinstance(schema_node, dict):
            found = schema_node
        else:
            found = _extends_map_schema(schema_node, schema_dir)
        if found is not None:
            if map_schema is not None and found != map_schema:
                # Competing map bases are ambiguous; keep the nested group.
                return None
            map_schema = found
        else:
            other_refs.append(ref)
    if map_schema is None:
        return None
    # A sibling base contributing real fields would be silently dropped
    # by the collapse — keep the nested group.
    if any(_resolve_extends(ref, schema_dir) for ref in other_refs):
        return None
    return map_schema


def _is_typed_node(node: Any) -> bool:
    """Return whether *node* is a ``cv.typed_schema`` node with at least one variant."""
    return (
        isinstance(node, dict)
        and node.get("type") == "typed"
        and isinstance(node.get("types"), dict)
        and bool(node["types"])
    )


def _typed_node(raw: dict, schema_dir: Path) -> dict | None:
    """Return the ``{typed_key, types}`` node for a ``cv.typed_schema`` field.

    Two upstream shapes carry it: the field is a direct ``type: typed``
    node, or it ``extends`` a named schema that is one (``image.file`` →
    ``image.TYPED_FILE_SCHEMA``). Returns ``None`` for anything else.
    """
    if _is_typed_node(raw):
        return raw
    inner = raw.get("schema")
    if isinstance(inner, dict):
        for ref in inner.get("extends") or []:
            target = _lookup_schema_ref(ref, schema_dir)
            if _is_typed_node(target):
                return target
    return None


# A typed_schema can be self-referential (``display_menu_base.items``'s
# ``menu`` variant nests ``items``). Expand only the outermost field; a
# nested typed field falls back to the bundle's bare string. Boxed in a
# list so the context manager mutates in place without a ``global``.
_expanding_typed = [False]


@contextlib.contextmanager
def _typed_expanding() -> Iterator[None]:
    _expanding_typed[0] = True
    try:
        yield
    finally:
        _expanding_typed[0] = False


def _build_typed_config_entries(
    typed_node: dict,
    schema_dir: Path,
    *,
    component_id: str = "",
    _seen_refs: frozenset[str] = frozenset(),
) -> list[dict]:
    """
    Render a typed_schema node as a discriminator select + gated fields.

    A field defined identically across variants is emitted once, gated on
    the set of variants carrying it (``depends_on_value_any``); a field in
    every variant is ungated. Differing definitions (e.g. a required local
    ``path`` vs an optional git sub-path) stay per-variant so each gate
    carries its own label / requiredness / default.
    """
    typed_key = typed_node.get("typed_key") or "type"
    types = typed_node.get("types") or {}

    with _typed_expanding():
        discriminator = _convert_field(
            typed_key, {"key": "Required", "values": {t: {} for t in types}}, schema_dir
        )

        # field key → [(type_name, converted entry)]; dict keeps first-seen order.
        by_key: dict[str, list[tuple[str, dict]]] = {}
        for type_name, variant in types.items():
            body = variant if isinstance(variant, dict) else {}
            for child in _convert_config_vars(
                body, schema_dir, component_id=component_id, _seen_refs=_seen_refs
            ):
                if child["key"] != typed_key:
                    by_key.setdefault(child["key"], []).append((type_name, child))

    variant_children: list[dict] = []
    for occurrences in by_key.values():
        # Group identical definitions; each group's gate is the variant
        # subset that carries it, in ``types`` declaration order.
        groups: list[tuple[dict, list[str]]] = []
        for type_name, child in occurrences:
            for existing, gate in groups:
                if child == existing:
                    gate.append(type_name)
                    break
            else:
                groups.append((child, [type_name]))
        for child, gate in groups:
            # Gate members are unique by construction, so a full-length
            # gate means the field is in every variant: ungated.
            if len(gate) == len(types):
                variant_children.append(child)
            else:
                variant_children.append(
                    {**child, "depends_on": typed_key, "depends_on_value_any": gate}
                )

    return [discriminator, *_sort_entries(variant_children)]


# ``font.file`` is a ``cv.typed_schema`` whose ``font_file_schema`` wrapper
# hides it from the schema generator, so the bundle keeps only a bare string
# — but the shared ``font.EXTERNAL_FONT_SCHEMA`` (weight / italic / refresh)
# does survive. Re-emit the local/gfonts/web skeleton statically and pull the
# shared fields back in via ``extends``, so the generic typed converter builds
# the editor without importing esphome. The skeleton is the only static part;
# the per-source field details come from the bundle.
_FONT_FILE_NODE: dict[str, Any] = {
    "key": "Required",
    "type": "typed",
    "typed_key": "type",
    "types": {
        "local": {"config_vars": {"path": {"key": "Required"}}},
        "gfonts": {
            "extends": ["font.EXTERNAL_FONT_SCHEMA"],
            "config_vars": {"family": {"key": "Required"}},
        },
        "web": {
            "extends": ["font.EXTERNAL_FONT_SCHEMA"],
            "config_vars": {"url": {"key": "Required"}},
        },
    },
    # No ``docs``: the bundle's own ``file`` node carries the description and
    # its help link, which the recovery merge preserves.
}

# Raw schema nodes for fields a custom validator hides from the bundle, applied
# before conversion (cf. ``_FIELD_OVERRIDES``, which patches converted entries).
_RAW_NODE_OVERRIDES: dict[tuple[str, str], dict] = {
    ("font", "file"): _FONT_FILE_NODE,
}


def _convert_field(  # noqa: PLR0912, PLR0915, C901
    key: str,
    raw: dict,
    schema_dir: Path,
    *,
    _seen_refs: frozenset[str] = frozenset(),
) -> dict | None:
    """Build a single ConfigEntry dict from a schema's config_var entry.

    ``_seen_refs`` is threaded into nested recursion to break
    ``extends`` cycles.
    """
    if not isinstance(raw, dict):
        # Some schemas use bare ``{}``-shaped placeholders for fields
        # whose details live in an extends-referenced base. Treat as
        # plain string optional.
        raw = {}

    # Required vs Optional vs GeneratedID
    schema_key = raw.get("key")
    required = schema_key == "Required"

    schema_type = raw.get("type")
    inner_schema = raw.get("schema")
    if schema_type == "schema" and _is_list_only_wrapper(inner_schema, schema_dir):
        raw = raw | {"is_list": True}
        schema_type = inner_schema = None
    data_type = raw.get("data_type")

    # Own-id fields ⇒ always rendered as a free-form id input. The
    # ``key: GeneratedID`` form auto-generates and stays under
    # "Advanced"; the ``key: Required`` + ``id_type`` form is a
    # required user-supplied id (e.g. ``output.gpio.id``).
    if _is_own_id_field(raw):
        return _build_id_entry(key, raw, required=required)

    # Resolve the entry type. Priority: explicit type → data_type
    # → enum shape → extends → docs hints → default-value hints → string.
    docs_text = raw.get("docs") or ""
    extends = (inner_schema or {}).get("extends") if isinstance(inner_schema, dict) else None

    entry_type = _TYPE_MAP.get(schema_type or "")
    if (
        entry_type == "nested"
        and isinstance(inner_schema, dict)
        and not inner_schema.get("config_vars")
        and not inner_schema.get("extends")
    ):
        # An empty ``type: schema`` wrapper (the bundle dumps
        # assignment-composed ``float_range`` validators this way);
        # fall through to docs / refinement typing instead of a
        # childless nested group.
        entry_type = None
    if entry_type is None and data_type in _DATA_TYPE_PRIMITIVE:
        entry_type = _DATA_TYPE_PRIMITIVE[data_type]

    # A bare ``type: trigger`` field (cover ``open_action``, sprinkler's
    # nested ``set_action`` …) is an action list edited in the automation
    # editor; the default ``trigger -> nested`` map yields an empty group
    # the frontend drops, so surface it as TRIGGER at any depth — the
    # edit-action event carries the full field path. Scoped to
    # no-inner-config_vars (a trigger with params still wants ``nested``).
    if schema_type == "trigger" and not (inner_schema or {}).get("config_vars"):
        entry_type = "trigger"

    # Polymorphic registry list (#941). Two upstream shapes:
    #   1. Lights' ``effects:`` carries ``{filter: [<ids>], key:
    #      Optional}`` with no ``type`` — collapse to the
    #      ``light_effects`` catalog.
    #   2. Sensors' / binary_sensors' / text_sensors' ``filters:``
    #      carries ``{type: registry, registry: <domain>.filter,
    #      is_list: true}`` — collapse to the shared ``filter``
    #      catalog (dedupe across domains).
    # The frontend's REGISTRY_LIST renderer pulls the matching
    # catalog and renders one row per item with a type picker.
    registry_name: str | None = None
    if key == "effects" and isinstance(raw.get("filter"), list) and raw["filter"]:
        entry_type = "registry_list"
        registry_name = "light_effects"
    elif (
        schema_type == "registry"
        and raw.get("is_list")
        and isinstance(raw.get("registry"), str)
        and raw["registry"].endswith(".filter")
    ):
        entry_type = "registry_list"
        registry_name = "filter"

    # An ``enum`` whose values are ``true`` and ``false`` is really a
    # boolean — the schema uses cv.boolean which produces this shape.
    if (entry_type == "string" or entry_type is None) and _looks_like_boolean_enum(raw):
        entry_type = "boolean"
    elif entry_type is None and "values" in raw:
        entry_type = "string"  # enum-shaped (options below)

    # ``extends: ["core.positive_time_period_*"]`` collapses to time_period
    # — even when the schema marked the entry as ``type: schema`` (most
    # _SENSOR_SCHEMA fields like ``expire_after`` come through that way).
    duration_min_unit: str | None = None
    if extends and not (inner_schema or {}).get("config_vars"):
        for ref in extends:
            scalar = _scalar_type_for_extends_ref(ref)
            if scalar is not None:
                entry_type = scalar
                duration_min_unit = _duration_min_unit_for_extends_ref(ref)
                break

    # Default-value hints — bare time strings like ``"60s"``, ``"5min"``.
    # The default comes off the validator; it outranks a hand-written
    # docs marker that calls the same field an int.
    if entry_type is None and _looks_like_time_period_default(raw.get("default")):
        entry_type = "time_period"

    # Docs-prefix hints — fields without explicit type lead with
    # ``**type**:`` markers we can parse out.
    if entry_type is None:
        prefix = _docs_type_marker(docs_text)
        entry_type = _DOC_PREFIX_TYPES.get(prefix)

    # Key-name fallback — ``icon`` / ``mac_address`` are usually
    # untyped strings in the schema.
    if entry_type is None and key == "icon":
        entry_type = "icon"

    if entry_type is None and inner_schema and inner_schema.get("config_vars"):
        entry_type = "nested"
    if entry_type is None:
        entry_type = "string"

    # Type promotion: prefer the explicit ``"sensitive"`` flag the upstream
    # esphome dumper emits for fields wrapped in ``cv.sensitive(...)`` (added
    # in esphome/esphome#16673; explicit migrations in #16677 cover api/wifi/
    # ota/mqtt/web_server passwords plus SSIDs); fall back to the local
    # key-name heuristic for older esphome versions that don't carry the
    # flag, or for unmigrated/third-party schemas.
    if entry_type == "string" and (
        raw.get("sensitive") or any(frag in key.lower() for frag in _SECRET_KEY_FRAGMENTS)
    ):
        entry_type = "secure_string"

    # Cleaned docs ⇒ description + help_link/docs_url candidate.
    docs = clean_docs(raw.get("docs"))
    references = _resolve_use_id_reference(raw)

    # Structural fields (wiring + pin selection) are kept on the main
    # form even when optional — users almost always want to see what's
    # wired to what.
    is_structural = entry_type == "pin" or bool(references)
    # Schema-author UI hint from upstream esphome
    # (esphome/esphome#16267, #17503): the dumper emits ``"visibility":
    # "ui" | "advanced" | "yaml_only"`` for fields whose ``cv.Optional`` /
    # ``cv.Required`` set a ``Visibility``. Absent → fall back to the name-based
    # heuristic (the long tail of fields the schema doesn't yet
    # annotate; as upstream adoption grows the heuristic rules out
    # of ``_classify_advanced`` can shrink toward zero).
    #
    # The cascade rule (a stricter parent forces its descendants
    # at-least as strict) is applied after leaf conversion by
    # :func:`_apply_visibility_cascade`. This function records the
    # per-field setting as the schema author wrote it; the cascade
    # pass walks the resulting tree and pushes parent strictness
    # down where descendants would otherwise be more visible.
    schema_visibility = raw.get("visibility")
    if schema_visibility == Visibility.UI:
        advanced = False
    else:
        advanced = schema_visibility == Visibility.ADVANCED or _classify_advanced(
            key, required=required, is_structural=is_structural
        )
    yaml_only = schema_visibility == Visibility.YAML_ONLY
    # Sub-sensor readings on multi-sensor platforms (DHT temperature /
    # humidity, debug.sensor's free / block / loop_time / ..., ADS1115's
    # named ADC reads) extend a base sensor schema; the bundle marks
    # the reference in ``schema.extends``. They're optional, so
    # ``_classify_advanced`` defaults them to advanced — but they're
    # the whole reason a multi-sensor platform exists, so surface them
    # on the main form rather than under "Show advanced settings"
    # (#983).
    if extends and _SUB_READING_BASE_SCHEMAS.intersection(extends):
        advanced = False

    default_value, gated_component = _extract_default(raw, key=key)
    options = _build_options(raw)
    default_value = _boolean_default_as_option(default_value, options)
    if (
        key in _PLATFORM_DEFAULTED_ADVANCED_KEYS
        and default_value is not None
        and not required
        and schema_visibility != Visibility.UI
    ):
        advanced = True
    entry: dict[str, Any] = {
        "key": key,
        "type": entry_type,
        "label": _key_to_label(key),
        "description": docs.text or None,
        "required": required,
        "default_value": default_value,
        "options": options,
        # ``allow_custom`` lets an options field also accept a free-typed
        # value (e.g. a font ``weight`` is a named weight *or* a raw int).
        "allow_custom_value": bool(raw.get("allow_custom")),
        "range": list(_DATA_TYPE_RANGE[data_type]) if data_type in _DATA_TYPE_RANGE else None,
        "display_format": "hex" if data_type in _DATA_TYPE_HEX else None,
        "registry": registry_name,
        # REGISTRY_LIST fields are inherently list-shaped — the
        # upstream ``filter: [...]`` schema doesn't carry an explicit
        # ``is_list`` flag, so the bool conversion of ``None`` would
        # otherwise emit ``multi_value: false`` and the parser /
        # serializer round-trip would miss the array contract.
        "multi_value": (True if entry_type == "registry_list" else bool(raw.get("is_list"))),
        # ``maybe_simple_value`` marker: the child key a bare scalar
        # expands into (``microphone: mic_id`` ==
        # ``microphone: {microphone: mic_id}``). Extends-aware: the
        # marker can live on an extended base (msa3xx's accel_schema).
        # NESTED-only per the model contract — a wrapper collapsed to a
        # primitive has no child entries for the key to name.
        "maybe_key": (_scalar_shorthand_key(raw, schema_dir) if entry_type == "nested" else None),
        "templatable": bool(raw.get("templatable")),
        "depends_on": None,
        "depends_on_value": None,
        "depends_on_value_not": None,
        "depends_on_component": gated_component,
        "references_component": references,
        # Pruned to restrictive references in ``_resolve_reference_classes``.
        "references_class": raw.get("use_id_type") if references else None,
        "pin_features": _resolve_pin_features(raw) if entry_type == "pin" else [],
        "pin_mode": None,
        "advanced": advanced,
        # ``yaml_only`` from the schema → ``hidden`` on the catalog
        # entry. The frontend already knows how to skip ``hidden``
        # entries; the rename keeps the consumer-facing surface
        # unchanged.
        "hidden": yaml_only,
        "help_link": docs.url,
        "translation_key": None,
        "translation_params": None,
        "platform_type": None,
    }
    if entry_type == "time_period" and duration_min_unit is not None:
        entry["duration_min_unit"] = duration_min_unit

    # Detect user-keyed maps (``key_type`` set in the raw entry).
    # ``logger.logs``, ``substitutions:`` and similar enumerate every
    # possible *valid* key as a separate config_var with the same
    # value-shape — that's a representation of "any string key,
    # uniform value type", not hundreds of distinct sub-fields.
    # Collapse to a single value template so the frontend can render a
    # dynamic ``add row`` editor instead of a wall of cloned forms.
    # A shared map base referenced through an extends-only wrapper
    # (api's ``data:`` → ``api.KEY_VALUE_SCHEMA``) carries ``key_type``
    # on the referenced body instead of the entry itself.
    map_schema = (
        inner_schema if "key_type" in raw else _extends_map_schema(inner_schema, schema_dir)
    )
    if isinstance(map_schema, dict):
        entry["type"] = "map"
        entry["config_entries"] = _build_map_value_template(map_schema, schema_dir)
        return entry

    # Discriminated union (``cv.typed_schema``): a ``type:`` / ``source:``
    # selector picks one variant's fields; render a nested group instead of
    # collapsing the whole union to a bare string.
    typed_node = _typed_node(raw, schema_dir)
    if typed_node is not None and not _expanding_typed[0]:
        entry["type"] = "nested"
        entry["config_entries"] = (
            _build_typed_config_entries(typed_node, schema_dir, _seen_refs=_seen_refs) or None
        )
        return entry

    # Recurse into nested schemas for type=nested.
    if entry_type == "nested" and isinstance(inner_schema, dict):
        inner = _convert_config_vars(inner_schema, schema_dir, _seen_refs=_seen_refs)
        if not inner and not inner_schema.get("extends"):
            # Every own child filtered away (a trigger-only group like
            # mitsubishi_cn105's vane) — drop the empty dead-end group.
            # An extends-carrying group stays: its emptiness is a cycle
            # guard or an unresolved base, not a dead end.
            return None
        entry["config_entries"] = inner or None
        entry["platform_type"] = _detect_platform_type(inner_schema)
        # When every child would render as advanced anyway, hide the
        # parent's expand affordance under "Advanced" too — no point
        # surfacing an empty group on the main form. We don't pull the
        # parent BACK to non-advanced based on a visible child:
        # required sub-fields like ``framework.components.name`` are
        # only meaningful when the user has chosen to use that group,
        # so leaving the parent's classification to ``_classify_advanced``
        # avoids accidentally exposing deeply technical groups.
        if inner and _all_inner_advanced(inner):
            entry["advanced"] = True
    elif entry_type == "pin":
        # Attach the long-form pin schema (mode flags + inverted) so
        # the editor can render an "Advanced" disclosure under every
        # pin field. Without this the visual editor only supports
        # the short ``pin: GPIO5`` form, which blocks configurations
        # like ``pin: { number: GPIO5, mode: { input: true, pullup:
        # true } }`` (issue #420). Number-only validators
        # (``internal_gpio_pin_number``: ethernet ``mdc_pin`` /
        # ``clk.pin``, ...) emit no ``schema`` flag and reject the
        # mapping form, so they keep the bare picker.
        if raw.get("schema"):
            entry["config_entries"] = list(_pin_long_form_extras(schema_dir)) or None
        else:
            entry["config_entries"] = None
    else:
        entry["config_entries"] = None

    return entry


@cache
def _pin_long_form_mode_flags(schema_dir: Path) -> tuple[str, ...]:
    """Return the mode-flag keys present in the bundle's pin schema.

    Cached read of ``esp32.json``'s ``pin.schema.config_vars.mode.schema``
    so a sync run with hundreds of pin entries pays the bundle parse
    once. Returns a tuple (immutable) so cache reuse can't leak
    mutations the way a shared dict / list could — the actual
    ``ConfigEntry`` dicts are built fresh on each call to
    ``_pin_long_form_extras``.

    Returns ``()`` for any unexpected bundle shape (file missing,
    non-JSON, JSON that parses to non-dict at any level along the
    ``esp32.pin.schema.config_vars.mode.schema.config_vars`` path).
    The caller treats an empty return as "skip the long-form
    extras", so pin entries fall back to the short-form picker
    rather than crashing the sync.
    """
    try:
        esp32_data = json.loads((schema_dir / "esp32.json").read_text())
    except (FileNotFoundError, ValueError, OSError):
        return ()
    if not isinstance(esp32_data, dict):
        return ()
    node: Any = esp32_data
    for key in ("esp32", "pin", "schema", "config_vars", "mode", "schema", "config_vars"):
        if not isinstance(node, dict):
            return ()
        node = node.get(key)
    if not isinstance(node, dict):
        return ()
    common_modes = ("input", "output", "pullup", "pulldown", "open_drain")
    return tuple(flag for flag in common_modes if flag in node)


@cache
def _pin_long_form_has_inverted(schema_dir: Path) -> bool:
    """Whether the bundle's pin schema declares an ``inverted`` field.

    Cached for the same reason as ``_pin_long_form_mode_flags`` —
    one bundle parse per sync run. Returns ``False`` on any
    unexpected shape so the caller drops the field rather than
    emitting one the bundle didn't claim.
    """
    try:
        esp32_data = json.loads((schema_dir / "esp32.json").read_text())
    except (FileNotFoundError, ValueError, OSError):
        return False
    if not isinstance(esp32_data, dict):
        return False
    node: Any = esp32_data
    for key in ("esp32", "pin", "schema", "config_vars"):
        if not isinstance(node, dict):
            return False
        node = node.get(key)
    return isinstance(node, dict) and "inverted" in node


def _pin_long_form_extras(schema_dir: Path) -> tuple[dict, ...]:
    """Return nested ConfigEntry dicts for the pin schema's long form.

    ESPHome's pin schema accepts both ``pin: GPIO5`` (the short form
    our existing pin picker handles) and ``pin: { number: GPIO5,
    mode: { input: true, pullup: true }, inverted: true }``. Today's
    catalog flat-maps ``type: pin`` to a leaf entry, so the visual
    editor can't drive the long form at all.

    Read the long-form fields from ``esp32.json``'s
    ``pin.schema.config_vars`` — ESP32's schema is the most complete
    of the bundled platforms and includes every common field. The
    common subset (``mode`` + ``inverted``) applies to every
    platform that has a pin schema (esp32, esp8266, rp2040, nrf52,
    host); platform-specific extras (``drive_strength`` on ESP32
    only, ``analog`` mode on esp8266/rp2040/nrf52/host) are
    intentionally excluded for first cut — the catalog entries
    are component-keyed, not platform-keyed, so a per-platform
    field on a pin shared across components can't be resolved
    here.

    The bundle parse is cached one level down (in
    ``_pin_long_form_mode_flags`` / ``_pin_long_form_has_inverted``)
    so the file read happens once per sync. *This* function builds
    the ``ConfigEntry`` dicts fresh on every call — downstream
    sync passes mutate ``config_entries`` in place, so a shared
    cache would let one component's edit leak into every other
    pin field. The cost of rebuilding is six dicts per pin entry,
    which is dwarfed by the rest of the sync work.
    """
    flags = _pin_long_form_mode_flags(schema_dir)
    extras: list[dict] = []
    if flags:
        mode_children = [
            _synthesise_long_form_extra(
                key=flag,
                type_="boolean",
                default_value=False,
                description=f"Set the {_key_to_label(flag).lower()} mode flag.",
            )
            for flag in flags
        ]
        extras.append(
            _synthesise_long_form_extra(
                key="mode",
                type_="nested",
                default_value=None,
                description=(
                    "Pin mode flags (input / output / pullup / pulldown / "
                    "open_drain). Combine flags as needed — e.g. input + "
                    "pullup for a button pulled to VCC."
                ),
                config_entries=mode_children,
            )
        )
    if _pin_long_form_has_inverted(schema_dir):
        extras.append(
            _synthesise_long_form_extra(
                key="inverted",
                type_="boolean",
                default_value=False,
                description=(
                    "Invert the logical level. ``true`` swaps high/low "
                    "in software so an active-low button reads as "
                    "active when grounded."
                ),
            )
        )
    return tuple(extras)


def _pin_schema_mode_mapping(node: Any) -> dict | None:
    """Return the underlying mapping of a pin-schema node, or ``None``.

    Unwraps voluptuous ``All`` wrappers (the native-platform pin schema is
    ``All(Schema(...), validate, finalize)``) and ``Schema`` objects down to
    the first ``dict`` so a flag mapping can be read off it regardless of how
    deeply ESPHome nests it.
    """
    if isinstance(node, dict):
        return node
    inner = getattr(node, "schema", None)
    if isinstance(inner, dict):
        return inner
    for sub in getattr(node, "validators", ()) or ():
        found = _pin_schema_mode_mapping(sub)
        if found is not None:
            return found
    return None


def _pin_registry_allowed_modes(schema: Any) -> list[str] | None:
    """Return the sorted ``mode`` flag keys a pin-registry schema permits.

    ``gpio_base_schema`` builds the ``mode`` value as a mapping of one
    ``Optional(flag): boolean`` per allowed flag; this walks to that mapping
    and reads the flag names. ``None`` when the schema exposes no parseable
    ``mode`` mapping (so the caller drops the registry rather than emitting a
    bogus empty allow-list).
    """
    top = _pin_schema_mode_mapping(schema)
    if top is None:
        return None
    for marker, value in top.items():
        if str(getattr(marker, "schema", marker)) != "mode":
            continue
        flags = _pin_schema_mode_mapping(value)
        if flags is None:
            return None
        return sorted(str(getattr(m, "schema", m)) for m in flags)
    return None


def _build_pin_registry_modes(component_stems: Iterable[str]) -> dict[str, list[str]]:
    """Map each external pin provider to the ``mode`` flags it allows.

    Pin providers register into ESPHome's ``PIN_SCHEMA_REGISTRY`` on import,
    so every component is imported first to populate it, then each registered
    schema is introspected for its allowed ``mode`` flags. Native target
    platforms (the ``Platform``-keyed entries) allow every checkbox flag and
    are skipped — only external providers (``pca9554``, ``sn74hc595``, …),
    keyed on the provider key that appears in a pin value, restrict the set.
    Returns ``{}`` when esphome isn't importable.
    """
    loader = _get_esphome_loader()
    if loader is None:
        return {}
    try:
        from esphome import pins
        from esphome.const import Platform
    except Exception:
        return {}
    for stem in component_stems:
        # Best-effort: most stems aren't pin providers and many don't import
        # standalone; we only need the ones that register a pin schema.
        with contextlib.suppress(Exception):
            loader.get_component(stem)
    out: dict[str, list[str]] = {}
    platform_names = {p.value for p in Platform}
    registry = pins.PIN_SCHEMA_REGISTRY
    for key in registry:
        # Native target platforms allow every checkbox flag, so scoping a native
        # pin would be a no-op; emit only the external providers (pca9554,
        # sn74hc595, …) that actually restrict, matched against the provider key
        # in the pin value. Natives register under both the ``Platform`` enum
        # and bare platform-name strings (rp2040, bk72xx, …), so filter on the
        # name rather than the key type.
        if str(key) in platform_names:
            continue
        entry = registry[key]
        schema = entry[1] if isinstance(entry, (tuple, list)) and len(entry) > 1 else entry
        modes = _pin_registry_allowed_modes(schema)
        if modes:
            out[str(key)] = modes
    return out


def _emit_pin_registry_modes_index(registry_modes: dict[str, list[str]]) -> None:
    """Write the aggregated ``{registry_key: [allowed_modes]}`` map.

    The components controller reads this once at startup so the frontend can
    scope the long-form pin Mode checkboxes per registry (an I2C expander like
    ``pca9554`` allows only ``input`` / ``output``). Atomic temp-then-replace.
    """
    next_path = _PIN_REGISTRY_MODES_INDEX_FILE.with_suffix(".json.next")
    next_path.write_bytes(
        orjson.dumps(registry_modes, option=orjson.OPT_SORT_KEYS | orjson.OPT_APPEND_NEWLINE)
    )
    next_path.replace(_PIN_REGISTRY_MODES_INDEX_FILE)


def _emit_migration_rules_index(esphome_version: str) -> None:
    """Write the sync-discovered generic rename rules for ``editor/migrate_config``.

    A row already in the committed artifact keeps its ``since``; a new row
    is stamped with *esphome_version*, the first esphome the sync saw it
    against. Always written — empty is the steady state. Atomic
    temp-then-replace.
    """
    committed = _committed_migration_rule_windows()
    rules = []
    for row, removed_in in sorted(
        _MIGRATION_RULES.items(), key=lambda item: item[0].artifact_order
    ):
        record: dict[str, str | None] = {"kind": row.kind, "old": row.old, "new": row.new}
        for name in MIGRATION_RULE_EXTRA_FIELDS[row.kind]:
            record[name] = getattr(row, name)
        record["since"] = committed[row][0] if row in committed else esphome_version
        record["removed_in"] = removed_in
        rules.append(record)
    next_path = _MIGRATION_RULES_INDEX_FILE.with_suffix(".json.next")
    next_path.write_bytes(
        orjson.dumps(
            {"rules": rules},
            option=orjson.OPT_SORT_KEYS | orjson.OPT_INDENT_2 | orjson.OPT_APPEND_NEWLINE,
        )
    )
    next_path.replace(_MIGRATION_RULES_INDEX_FILE)


def _emit_platform_capabilities_index() -> None:
    """Write the static esphome platform metadata the dashboard reads at runtime.

    Importing ``esphome.components.esp32`` / ``.wifi`` at runtime drags in espidf
    / requests / ``esphome.config`` (~0.5-1.5s of cold start on a slow SBC) just
    to read these membership lists. Snapshot them here, where esphome is already
    imported, so the long-lived process reads a cheap JSON instead and never
    imports ``esphome.components.*``. Atomic temp-then-replace.
    """
    import esphome
    from esphome.components.esp32.boards import BOARDS as ESP32_BOARDS
    from esphome.components.esp32.const import KEY_VARIANT, VARIANTS
    from esphome.components.rp2.boards import BOARDS as RP2_BOARDS
    from esphome.components.wifi import NO_WIFI_VARIANTS

    # Static-per-platform download types. For esp32 / esp8266 / rp2040
    # ``get_download_types`` returns a fixed file list (only the discarded
    # ``download`` filename interpolates the device name), so snapshot
    # ``{title, description, file}`` with a sentinel storage. libretiny (reads
    # the build's firmware.json) and nrf52 (probes built files) are build-dir
    # dependent and stay out of the index — device-builder-helper handles them.
    # firmware_bin_path must be set: since esphome 2026.9 an unset path
    # means "never built" and get_download_types returns no entries.
    sentinel = SimpleNamespace(name="{name}", firmware_bin_path="firmware.bin")
    download_types: dict[str, list[dict[str, str]]] = {}
    for component in ("esp32", "esp8266", RP2_CANONICAL_PLATFORM):
        module = importlib.import_module(f"esphome.components.{component}")
        download_types[component] = [
            {
                "title": entry.get("title", ""),
                "description": entry.get("description", ""),
                "file": entry["file"],
            }
            for entry in module.get_download_types(sentinel)
        ]

    # Every shipped component directory name (documented or not). The
    # dashboard derives log-tag doc aliases for undocumented internals
    # (esp32_ble_client, web_server_base) from this, instead of importing
    # or scanning esphome at runtime.
    components_dir = Path(esphome.__file__).parent / "components"
    component_names = sorted(
        entry.name
        for entry in components_dir.iterdir()
        if entry.is_dir() and not entry.name.startswith("_")
    )

    logger_defaults, logger_values = _logger_interface_snapshot()
    payload = {
        "component_names": component_names,
        "esp32_variants": sorted(VARIANTS),
        "esp32_no_wifi_variants": sorted(NO_WIFI_VARIANTS),
        # ``{pio_board: variant}`` so the dashboard can resolve a device's
        # chip variant when its YAML names only the board.
        "esp32_board_variants": {
            board: info[KEY_VARIANT] for board, info in sorted(ESP32_BOARDS.items())
        },
        # The dashboard resolves a device's chip from its YAML ``board:``.
        "board_mcus": board_mcus(),
        # And an nRF52's bootloader, when its YAML names only the board.
        "nrf52_board_bootloaders": _nrf52_board_bootloaders(),
        "nrf52_board_variants": nrf52_board_variants(),
        "libretiny_families": list(_libretiny_families()),
        "logger_interface_defaults": logger_defaults,
        "logger_interface_values": logger_values,
        "rp2040_no_wifi_boards": sorted(
            board for board, info in RP2_BOARDS.items() if not info.get("wifi", False)
        ),
        "download_types": download_types,
    }
    next_path = _PLATFORM_CAPABILITIES_INDEX_FILE.with_suffix(".json.next")
    next_path.write_bytes(
        orjson.dumps(payload, option=orjson.OPT_SORT_KEYS | orjson.OPT_APPEND_NEWLINE)
    )
    next_path.replace(_PLATFORM_CAPABILITIES_INDEX_FILE)


def _nrf52_board_bootloaders() -> dict[str, str]:
    """``{pio_board: bootloader}``: the first of each nRF52 board's list, ESPHome's default."""
    from esphome.components.nrf52.boards import BOARDS_ZEPHYR
    from esphome.components.zephyr.const import KEY_BOOTLOADER

    return {
        board: info[KEY_BOOTLOADER][0]
        for board, info in sorted(BOARDS_ZEPHYR.items())
        if info.get(KEY_BOOTLOADER)
    }


def _logger_default_key(key: str) -> str:
    """Canonical spelling of a ``SplitDefault`` key; ``nrf52_54l15`` is the ``NRF54L15``."""
    if key.startswith("nrf52_"):
        key = "nrf" + key.removeprefix("nrf52_")
    return normalize_chip_variant(key)


def _logger_interface_snapshot() -> tuple[dict[str, str], list[str]]:
    """
    Snapshot logger's ``hardware_uart`` defaults and legal values.

    Defaults come from the live ``SplitDefault`` table, re-keyed to the
    dashboard's canonical platform / variant spelling; rows resolving to the
    SDK-runtime ``DEFAULT`` (libretiny) are dropped as unknowable.
    """
    from esphome import loader
    from esphome.components import logger as logger_component
    from esphome.components.esp32.const import VARIANTS

    raw = _collect_platform_defaults(loader.get_component("logger")).get(("hardware_uart",), {})
    if not raw:
        raise RuntimeError("logger hardware_uart SplitDefault table not found")
    # The key set the runtime can look up: platform keys plus the live
    # esp32 variants, spelled through the same normalizers the runtime
    # uses, so a brand-new chip syncs the day it lands; only a genuinely
    # unknown platform key fails the sync loudly.
    known_keys = (
        {p.value for p in Platform}
        | {normalize_chip_variant(v) for v in VARIANTS}
        | {normalize_chip_variant(v) for v in nrf52_variants()}
    )
    defaults: dict[str, str] = {}
    for key, value in sorted(raw.items()):
        if value == "DEFAULT":
            continue
        canonical = _logger_default_key(key)
        if canonical not in known_keys:
            raise RuntimeError(
                f"logger hardware_uart default key {key!r} does not map onto a "
                "known platform/variant — update the dashboard's platform "
                "vocabulary before syncing"
            )
        defaults[canonical] = str(value)
    values = sorted(
        value for value in logger_component.HARDWARE_UART_TO_UART_SELECTION if value != "DEFAULT"
    )
    return defaults, values


def _synthesise_long_form_extra(
    *,
    key: str,
    type_: str,
    default_value: Any,
    description: str,
    config_entries: list[dict] | None = None,
) -> dict:
    """Build a ConfigEntry-shaped dict for a synthesised long-form pin field.

    Mirrors the shape ``_convert_field`` produces but with the small
    set of fields the long-form pin extras actually need; the rest
    default to safe values so the consumer can treat synthesised and
    schema-derived entries uniformly. Marked ``advanced=True`` —
    the long-form fields are an opt-in disclosure under the pin
    picker, never on the main form.
    """
    return {
        "key": key,
        "type": type_,
        "label": _key_to_label(key),
        "description": description,
        "required": False,
        "default_value": default_value,
        "options": None,
        "allow_custom_value": False,
        "range": None,
        "display_format": None,
        "multi_value": False,
        "templatable": False,
        "depends_on": None,
        "depends_on_value": None,
        "depends_on_value_not": None,
        "depends_on_component": None,
        "references_component": None,
        "pin_features": [],
        "pin_mode": None,
        "advanced": True,
        "hidden": False,
        "help_link": None,
        "translation_key": None,
        "translation_params": None,
        "platform_type": None,
        "config_entries": config_entries,
    }


def _build_map_value_template(
    inner_schema: dict,
    schema_dir: Path,
) -> list[dict] | None:
    """Build a single-entry list describing the value type of a map field.

    The schema's ``key_type`` pattern enumerates every accepted key as
    a config_var carrying the value's shape. Take the first one as a
    template (they're all identical for true maps; any inconsistency
    is upstream noise we can safely flatten). The entry is keyed
    ``"value"`` so the frontend has a stable binding name.
    """
    config_vars = inner_schema.get("config_vars") or {}
    if not config_vars:
        return None
    sample_raw = next(iter(config_vars.values()))
    if not isinstance(sample_raw, dict):
        return None
    template = _convert_field("value", sample_raw, schema_dir)
    return [template] if template else None


def _build_id_entry(key: str, raw: dict, *, required: bool = False) -> dict:
    """Build a ConfigEntry for an own-id field.

    Auto-generated ids (``key: GeneratedID``) stay flagged advanced —
    most users let ESPHome derive them. Required / Optional ids
    (``key: Required`` with ``id_type``) stay on the main form because
    the user has to supply them. ``references_component`` is never set:
    own ids are free-form names, not references to other components.
    """
    docs = clean_docs(raw.get("docs"))
    is_generated = raw.get("key") == "GeneratedID"
    return {
        "key": key,
        "type": "id",
        "label": _key_to_label(key),
        "description": docs.text or None,
        "required": required,
        "default_value": None,
        "options": None,
        "allow_custom_value": False,
        "range": None,
        "multi_value": False,
        "templatable": False,
        "depends_on": None,
        "depends_on_value": None,
        "depends_on_value_not": None,
        "depends_on_component": None,
        "references_component": None,
        "pin_features": [],
        "pin_mode": None,
        "advanced": is_generated and not required,
        "hidden": False,
        "help_link": docs.url,
        "translation_key": None,
        "translation_params": None,
        "config_entries": None,
        "platform_type": None,
    }


# The three upstream default-marker idioms: a trailing ``*(default)*``,
# a leading ``(Default)``, or docs that are nothing but ``Default``.
_DEFAULT_MARKER_RE = re.compile(
    r"\s*\*\(default\)\*\s*$|^\(default\)[\s:.]*|^\(?default\)?\.?$", re.IGNORECASE
)


def _split_default_marker(docs: str) -> tuple[str, bool]:
    """Strip any default-marker idiom, reporting whether one was present."""
    docs = docs.strip()
    stripped = _DEFAULT_MARKER_RE.sub("", docs).strip()
    return stripped, stripped != docs


# Docs longer than a dropdown row can't work as a label even without
# terminal punctuation (truncated upstream docstrings hit this).
_MAX_OPTION_LABEL_LENGTH = 60


def _is_sentence_docs(docs: str) -> bool:
    """Whether *docs* reads as sentence prose rather than an option label."""
    docs = docs.rstrip()
    return len(docs) > _MAX_OPTION_LABEL_LENGTH or docs.endswith((".", "!", "?"))


def _boolean_default_as_option(default: Any, options: list[dict] | None) -> Any:
    """Return the option esphome reads as boolean *default* (``True`` -> ``ON``), else *default*."""
    if not isinstance(default, bool) or not options:
        return default
    from esphome import config_validation as cv

    for option in options:
        try:
            if cv.boolean(option["value"]) is default:
                return option["value"]
        except cv.Invalid:
            continue
    return default


def _enum_default(raw: dict) -> str | None:
    """Resolve the schema-marked default among an enum's values."""
    values = raw.get("values")
    if not isinstance(values, dict):
        return None
    for value, info in values.items():
        if isinstance(info, dict) and (
            info.get("default") or _split_default_marker(info.get("docs") or "")[1]
        ):
            return value
    return None


def _build_options(raw: dict) -> list[dict] | None:
    """
    Build a list of ``{label, value[, description]}`` dicts from a schema's enum values.

    Label-like docs replace the label; sentence prose lands in
    ``description``.
    """
    values = raw.get("values")
    if not isinstance(values, dict):
        return None
    stripped_docs = {
        value: _split_default_marker(info["docs"])[0]
        for value, info in values.items()
        if isinstance(info, dict) and info.get("docs")
    }
    # Classify per enum, not per value: one sentence-styled sibling means
    # the docs are prose, and a menu mixing value labels with docs labels
    # is wrong either way (sensor.pid's ERROR vs its sibling terms).
    demote_all = any(_is_sentence_docs(docs) for docs in stripped_docs.values())
    options: list[dict] = []
    for value, info in values.items():
        label = value or "(none)"
        option = {"label": label, "value": value}
        if isinstance(info, dict):
            if docs := stripped_docs.get(value, ""):
                if demote_all:
                    option["description"] = _clean_description_text(docs)
                else:
                    option["label"] = docs
            # variant_enum: each value carries the variants that accept it;
            # lowercase to match the board catalog ``esphome.variant`` form.
            if variants := info.get("variants"):
                # Dedupe + sort so the wire form is stable and matches the
                # introspection path, whichever source produced it.
                option["variants"] = sorted({str(v).lower() for v in variants})
        options.append(option)
    return options or None


def _coerce_default(value: Any) -> Any:
    """Pass through scalar defaults; coerce schema-string trues/falses."""
    if value is None:
        return None
    if isinstance(value, str):
        if value.lower() == "true":
            return True
        if value.lower() == "false":
            return False
    return value


def _extract_default(raw: dict, key: str = "") -> tuple[Any, str | None]:
    """Resolve ``(default_value, depends_on_component)`` for a field.

    Precedence: ``default_with`` (``cv.OnlyWith``,
    esphome/esphome#16276), then plain ``default``, then an enum
    value marked default (:func:`_enum_default`). ``default_without``
    (``cv.OnlyWithout``) has inverse-gate semantics that
    ``depends_on_component`` can't model — no default surfaces for
    those fields. Chip names never gate; of the rest, multi-component
    ``default_with`` picks the first and logs a warning (no upstream
    call site uses a list today). *key* is the field name for the
    log context.
    """
    if (gated := raw.get("default_with")) is not None:
        chips = _target_platform_names()
        components = [c for c in gated.get("components") or [] if c not in chips]
        if len(components) > 1:
            _LOGGER.warning(
                "%s: default_with with multiple components %s; only "
                "the first (%s) will be used as depends_on_component.",
                key or "<unknown>",
                components,
                components[0],
            )
        return _coerce_default(gated.get("value")), components[0] if components else None
    default = _coerce_default(raw.get("default"))
    if default is None:
        default = _enum_default(raw)
    return default, None


def _reference_namespace(qualified: str) -> str | None:
    """Catalog reference domain for a ``'ns::Class'``; None if unqualified."""
    # Shared by the reference side (use_id_type) and provider side (id
    # parents) so the two always map a namespace the same way.
    if not isinstance(qualified, str):
        return None
    qualified = qualified.removeprefix("esphome::")
    if "::" not in qualified:
        return None
    namespace = qualified.split("::", 1)[0]
    return _USE_ID_NAMESPACE_OVERRIDES.get(namespace, namespace)


def _resolve_use_id_reference(raw: dict) -> str | None:
    """Map ``use_id_type: 'ns::Class'`` to a component domain.

    ``use_id_type`` is the schema's marker for *cross-references* —
    fields like ``i2c_id`` that point at another component instance.
    Do NOT confuse with ``id_type``, which describes the type of id
    this field *creates* (its own id) — those are free-form strings,
    not references.
    """
    return _reference_namespace(raw.get("use_id_type"))


def _is_own_id_field(raw: dict) -> bool:
    """Return True iff this field defines the component's own id.

    Two shapes signal an own-id:
      - ``key: "GeneratedID"`` — auto-generated id (rare to set manually)
      - ``id_type: { class: ... }`` without ``use_id_type`` — required
        or optional id field whose type the schema knows but which is
        still the *component's own* identifier, not a reference.

    A ``use_id_type`` always wins: ``cv.use_id`` cross-references
    (``i2c_id``, ``uart_id``, …) are wrapped in ``cv.GenerateID(...)``
    so their schema key is ``GeneratedID`` too, but they point at
    *another* component and must keep ``references_component``.
    """
    if raw.get("use_id_type"):
        return False
    if raw.get("key") == "GeneratedID":
        return True
    return bool(isinstance(raw.get("id_type"), dict) and "use_id_type" not in raw)


def _config_schema(section: dict) -> dict:
    """Return the component's ``CONFIG_SCHEMA`` node (carries ``schema`` + ``types``)."""
    return (section.get("schemas") or {}).get("CONFIG_SCHEMA") or {}


def _implemented_classes(section: dict, schema_dir: Path) -> dict[str, list[list[str]]]:
    """
    Each implemented ``ns::Class`` → every YAML key-path declaring such an id.

    Walks the whole ``CONFIG_SCHEMA`` subtree (nested objects/lists plus
    ``types`` variants, which are flattened in YAML so add no path segment);
    a class may appear at several paths and all are kept. Matched against
    referenced classes by full class, not namespace. A block inherits the
    ``id`` and the sub-blocks of its ``extends`` bases, so multi-entity
    sub-blocks count wherever they are declared (``sensor._SENSOR_SCHEMA``,
    ``bme280_base.CONFIG_SCHEMA_BASE``). See :func:`_record_id_classes` for
    which classes a path contributes.
    """
    config_schema = _config_schema(section)
    entity_classes = _root_entity_classes(schema_dir)
    out: dict[str, list[list[str]]] = {}
    frontier: list[_WalkFrame] = []
    _push_config_vars(frontier, config_schema, [], schema_dir)
    while frontier:
        frame = frontier.pop()
        if not isinstance(frame.config_vars, dict):
            continue
        for name, field_def in frame.config_vars.items():
            if not isinstance(field_def, dict):
                continue
            field_path = [*frame.path, name]
            _record_id_classes(out, field_def, field_path, entity_classes)
            ref = frame.inherited.get(name)
            seen = frame.seen if ref is None else frame.seen | {ref}
            _push_config_vars(frontier, field_def, field_path, schema_dir, seen)
    return out


class _WalkFrame(NamedTuple):
    """One ``config_vars`` mapping queued for the id walk, under *path*."""

    config_vars: Any
    path: list[str]
    # ``extends`` refs expanded up the path, so a self-referential base (lvgl
    # widgets) is not expanded again; ``inherited`` maps a key drawn from a
    # base to the ref it came through.
    seen: frozenset[str]
    inherited: dict[str, str]


def _push_config_vars(
    frontier: list[_WalkFrame],
    node: dict,
    path: list[str],
    schema_dir: Path,
    seen: frozenset[str] = frozenset(),
) -> None:
    """Queue *node*'s own and per-variant ``config_vars`` for the walk, under *path*."""
    config_vars = _schema_config_vars(node)
    base = config_vars if isinstance(config_vars, dict) else {}
    schema = node.get("schema")
    inherited: dict[str, str] = {}
    # Only the inherited ``id`` and sub-blocks merge. A flat inherited field
    # would record a sibling id declaration (``mqtt_id``) at this path.
    if isinstance(schema, dict) and schema.get("extends"):
        merged, origin = _merge_extends_config_vars(schema, schema_dir, seen)
        inherited = {
            key: ref for key, ref in origin.items() if key == "id" or _has_sub_schema(merged[key])
        }
        config_vars = {**{key: merged[key] for key in inherited}, **base}
    frontier.append(_WalkFrame(config_vars, path, seen, inherited))
    frontier.extend(_WalkFrame(cv, path, seen, {}) for cv in _variant_config_vars(node))


def _has_sub_schema(field_def: Any) -> bool:
    """Whether *field_def* carries a ``schema`` or ``types`` mapping the walk descends into."""
    return isinstance(field_def, dict) and (
        isinstance(field_def.get("schema"), dict) or isinstance(field_def.get("types"), dict)
    )


def _schema_config_vars(node: dict) -> Any:
    """Return the ``schema.config_vars`` mapping under a schema/field node, or None."""
    schema = node.get("schema")
    return schema.get("config_vars") if isinstance(schema, dict) else None


def _variant_config_vars(node: dict) -> list[Any]:
    """Return each ``types.<variant>.config_vars`` mapping under a node."""
    types = node.get("types")
    if not isinstance(types, dict):
        return []
    return [v.get("config_vars") for v in types.values() if isinstance(v, dict)]


def _record_id_classes(
    out: dict[str, list[list[str]]],
    field_def: dict,
    path: list[str],
    entity_classes: frozenset[str],
) -> None:
    """
    Append *path* to ``out`` for each id-creation class *field_def* declares.

    Parent (interface) classes count at any depth; the leaf own-class counts
    at the component root (``len(path) == 1``, not the literal ``"id"`` key,
    which can be ``output_id`` / ``raw_data_id`` / ...) and, nested, only
    when it is one of *entity_classes* — a sub-entity's ``sensor::Sensor``.
    """
    id_type = _own_id_type(field_def)
    if id_type is None:
        return
    classes = _declared_classes(id_type)
    own = id_type.get("class")
    # A nested non-entity own-class id stays unrecorded; advertising it
    # would conflate same-namespace classes (a ``display::DisplayPage``
    # posing as the display a ``display_id`` wants).
    if len(path) > 1 and own in classes and own not in entity_classes:
        classes.remove(own)
    for cls in classes:
        out.setdefault(cls, []).append(path)


def _own_id_type(field_def: Any) -> dict | None:
    """Return the ``id_type`` of an id declaration; None for a reference or a plain field."""
    if not isinstance(field_def, dict) or "use_id_type" in field_def:
        return None
    id_type = field_def.get("id_type")
    return id_type if isinstance(id_type, dict) else None


def _declared_classes(id_type: dict) -> list[str]:
    """Return the ``class`` then ``parents`` of an ``id_type``, strings only."""
    return [
        cls
        for cls in [id_type.get("class"), *(id_type.get("parents") or [])]
        if isinstance(cls, str)
    ]


@cache
def _root_entity_classes(schema_dir: Path) -> frozenset[str]:
    """Every class some platform of the class's own domain declares at its root."""
    classes: set[str] = set()
    for top_key, section in _iter_bundle_sections(schema_dir):
        domain, _stem = _split_qualified_key(top_key)
        if domain in _PLATFORM_DOMAINS:
            classes.update(_root_domain_classes(section, domain, schema_dir))
    return frozenset(classes)


def _root_domain_classes(section: dict, domain: str, schema_dir: Path) -> set[str]:
    """Return the *domain*-namespaced classes *section* declares at its root."""
    frontier: list[_WalkFrame] = []
    _push_config_vars(frontier, _config_schema(section), [], schema_dir)
    return {
        cls
        for frame in frontier
        if isinstance(frame.config_vars, dict)
        for field_def in frame.config_vars.values()
        if (id_type := _own_id_type(field_def)) is not None
        for cls in _declared_classes(id_type)
        if _reference_namespace(cls) == domain
    }


def _iter_bundle_sections(schema_dir: Path) -> Iterable[tuple[str, dict]]:
    """Yield every ``(top_key, section)`` mapping in the bundle, skipping unreadable files."""
    for path in iter_schema_files(schema_dir):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _LOGGER.warning("Skipping unreadable schema file %s", path.name)
            continue
        if not isinstance(raw, dict):
            continue
        for top_key, section in raw.items():
            if isinstance(section, dict):
                yield top_key, section


def _collect_referenced_classes(schema_dir: Path) -> set[str]:
    """Every full ``ns::Class`` named by a ``use_id`` reference in the bundle."""
    referenced: set[str] = set()
    for _top_key, section in _iter_bundle_sections(schema_dir):
        stack: list[Any] = [section]
        while stack:
            node = stack.pop()
            if isinstance(node, dict):
                if isinstance(use_id := node.get("use_id_type"), str):
                    referenced.add(use_id)
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
    return referenced


_PIN_FEATURE_VALUES = frozenset(f.value for f in PinFeature)


def _resolve_pin_features(raw: dict) -> list[str]:
    """Translate the schema's ``modes`` list into PinFeature enum keys.

    Drops GPIO mode flags (input / output / pullup / pulldown /
    open_drain) that the schema mixes in; only hardware-capability
    tags (adc, dac, i2c_*, spi_*, ...) belong on
    ``ConfigEntry.pin_features``.
    """
    modes = raw.get("modes") or []
    return [m for m in modes if isinstance(m, str) and m in _PIN_FEATURE_VALUES]


def _detect_platform_type(inner_schema: dict) -> str | None:
    """Infer the platform_type for a NESTED entry from its extends list.

    A nested entry like ``dht.humidity`` extends ``sensor._SENSOR_SCHEMA``
    — that's the signal it represents an entity sub-reading. We surface
    ``"sensor"`` here so the frontend renders it with the sensor base
    fields (name, device_class, ...) on top.
    """
    for ref in inner_schema.get("extends") or []:
        prefix = ref.split(".", 1)[0]
        if prefix in _PLATFORM_DOMAINS:
            return prefix
    return None


# Tokens that should render upper-case in labels rather than the
# Title-case ``str.title()`` produces. Limit this list to widely-
# recognised technical acronyms and signal names — anything more
# component-specific belongs in a per-component override (issue #401).
_LABEL_ACRONYMS = frozenset(
    {
        # Bus / peripheral / pin signals
        "ADC",
        "BCLK",
        "CS",
        "DAC",
        "DIO",
        "DMA",
        "EN",
        "GPIO",
        "HSYNC",
        "I2C",
        "INT",
        "IO",
        "IRQ",
        "JTAG",
        "LNA",
        "LRCLK",
        "MCLK",
        "MISO",
        "MOSI",
        "PA",
        "PCLK",
        "PCNT",
        "PWM",
        "RMT",
        "RST",
        "RX",
        "SCK",
        "SCL",
        "SCLK",
        "SDA",
        "SDO",
        "SPI",
        "TX",
        "UART",
        "USB",
        "VSYNC",
        # Networking
        "AP",
        "API",
        "BSSID",
        "DHCP",
        "DNS",
        "HTTP",
        "HTTPS",
        "IP",
        "MAC",
        "MQTT",
        "NTP",
        "OTA",
        "QOS",
        "SSID",
        "SSL",
        "TCP",
        "TLS",
        "UDP",
        "URI",
        "URL",
        # Wireless / RF
        "BLE",
        "FSK",
        "MSK",
        "NFC",
        "OOK",
        "RF",
        "RFID",
        # Display / colour
        "BGR",
        "LCD",
        "LED",
        "OLED",
        "RGB",
        "RGBW",
        "TFT",
        "WRGB",
        # Identifier / common
        "CRC",
        "CPU",
        "ECC",
        "ID",
        "PID",
        "PSRAM",
        "RAM",
        "UID",
        "UUID",
        "VID",
        # Power / electrical
        "AC",
        "DC",
        "GFCI",
        "MPPT",
        "PV",
        "RMS",
        # Sensors / air-quality
        "CO",
        "CO2",
        "IR",
        "NOX",
        "PM",
        "TVOC",
        "UV",
        "VOC",
        # OpenTherm domain (used heavily in the climate catalog)
        "CH",
        "DHW",
    }
)

# Match an alpha prefix followed by a digit cluster (``Dio0``,
# ``Co2``) so we can upper-case acronym + digit tokens together.
_TRAILING_DIGITS_RE = re.compile(r"^([A-Za-z]+)(\d+)$")


def _key_to_label(key: str) -> str:
    """
    Turn a config-var key into a human-friendly label for the visual editor.

    Title-cases the key after replacing underscores with spaces, then
    upper-cases any token (or alpha prefix of an alpha+digit token)
    that matches a known technical acronym — so ``cs_pin`` renders
    as ``CS Pin`` and ``dio0_pin`` as ``DIO0 Pin``.
    """
    titled = key.replace("_", " ").title()
    tokens: list[str] = []
    for tok in titled.split(" "):
        if tok.upper() in _LABEL_ACRONYMS:
            tokens.append(tok.upper())
            continue
        match = _TRAILING_DIGITS_RE.match(tok)
        if match and match.group(1).upper() in _LABEL_ACRONYMS:
            tokens.append(match.group(1).upper() + match.group(2))
            continue
        tokens.append(tok)
    return " ".join(tokens)


def _classify_advanced(key: str, *, required: bool, is_structural: bool) -> bool:
    """Decide whether an entry hides behind the "Advanced" toggle.

    Order of precedence:
      1. Structural fields (pins, bus references) — never advanced.
      2. Required fields — never advanced.
      3. ADVANCED_IMPORTANT_KEYS (id, comment) — always advanced.
      4. IMPORTANT_KEYS — never advanced.
      5. ADVANCED_BASE_KEYS — always advanced.
      6. Default: advanced when optional.
    """
    if is_structural:
        return False
    if required:
        return False
    if key in _ADVANCED_IMPORTANT_KEYS:
        return True
    if key in _IMPORTANT_KEYS:
        return False
    if key in _ADVANCED_BASE_KEYS:
        return True
    return True


def _all_inner_advanced(inner: list[dict]) -> bool:
    """Return True iff every inner entry is advanced (else False).

    Empty groups return False so a NESTED parent isn't accidentally
    hidden when its inner entries couldn't be resolved. An entry that
    is advanced only because the platform pre-filled it (defaulted
    icon / device_class) doesn't count — a sub-reading whose sole
    field is a defaulted device_class (as5600 magnitude,
    xiaomi_mjyd02yla light) must stay discoverable on the main form
    (#983).
    """
    if not inner:
        return False
    return all(
        e.get("advanced")
        and not (
            e.get("key") in _PLATFORM_DEFAULTED_ADVANCED_KEYS and e.get("default_value") is not None
        )
        for e in inner
    )


def _sort_entries(entries: list[dict]) -> list[dict]:
    """Sort: not-advanced first, then within each group by IMPORTANT_KEY_ORDER."""
    rank = {k: i for i, k in enumerate(_IMPORTANT_KEY_ORDER)}
    fallback = len(_IMPORTANT_KEY_ORDER)

    def sort_key(e: dict) -> tuple[int, int, str]:
        return (
            1 if e.get("advanced") else 0,
            rank.get(e["key"], fallback),
            e["key"],
        )

    return sorted(entries, key=sort_key)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _split_qualified_key(top_key: str) -> tuple[str, str]:
    """Split a schema top-level key into ``(domain, stem)``.

    Schema files key multi-platform components as ``<stem>.<domain>``
    (e.g. ``dht.sensor`` — DHT as a sensor platform). For unqualified
    keys we return ``("", top_key)``.
    """
    if "." in top_key:
        stem, domain = top_key.split(".", 1)
        return domain, stem
    return "", top_key


def _lookup_index_meta(component_id: str, top_key: str, index: SchemaIndex) -> dict:
    """Find the merged-index metadata for a catalog entry.

    Tries the catalog id first (``sensor.dht``, ``wifi``), then the bare
    stem (``dht``). Returns an empty dict if neither matches.
    """
    return (
        index.metadata.get(component_id)
        or index.metadata.get(top_key)
        or index.metadata.get(top_key.split(".", 1)[0])
        or {}
    )


def _docs_type_marker(docs: str) -> str | None:
    """Extract the ``**type**:`` marker from a docs string, if any.

    Handles bare bold (``**boolean**:``) and bracketed-link forms
    (``**[Time](...)**:``). Returns the inner text or None when no
    marker is present.
    """
    if not docs:
        return None
    m = re.match(r"^\*\*\[?([^\]*]+)\]?(?:\([^)]+\))?\*\*\s*[:\-]", docs)
    return m.group(1).strip() if m else None


def _looks_like_boolean_enum(raw: dict) -> bool:
    """Return True iff ``raw['values']`` is exactly ``{true, false}``."""
    values = raw.get("values")
    if not isinstance(values, dict):
        return False
    keys = {str(k).lower() for k in values}
    return keys in ({"true", "false"}, {"true", "false", "yes", "no"})


def _looks_like_time_period_default(value: Any) -> bool:
    """Return True iff *value* is a string shaped like a time period."""
    if not isinstance(value, str):
        return False
    return bool(_TIME_PERIOD_DEFAULT.match(value.strip().replace(" ", "")))


def _has_config_schema(section: dict) -> bool:
    """Check whether *section* exposes its own ``CONFIG_SCHEMA``."""
    schemas = section.get("schemas")
    return isinstance(schemas, dict) and "CONFIG_SCHEMA" in schemas


def _strip_anchor(url: str) -> str:
    """Drop ``#anchor`` from a URL to get the bare component-page link."""
    if "#" in url:
        return url.split("#", 1)[0]
    return url


# Hardware acronyms that should retain their canonical capitalisation
# in derived component names. Applied AFTER the default ``str.title()``
# (which gives e.g. "Rc522 Spi") to recover "RC522 SPI".
_ACRONYM_NORMALISATIONS: dict[str, str] = {
    "Adc": "ADC",
    "Dac": "DAC",
    "Bldc": "BLDC",
    "Bme": "BME",
    "I2C": "I²C",
    "I2c": "I²C",
    "Spi": "SPI",
    "Uart": "UART",
    "Ble": "BLE",
    "Pwm": "PWM",
    "Gpio": "GPIO",
    "Rgb": "RGB",
    "Rgbw": "RGBW",
    "Rgbww": "RGBWW",
    "Cwww": "CWWW",
    "Led": "LED",
    "Lcd": "LCD",
    "Lvgl": "LVGL",
    "Oled": "OLED",
    "Tft": "TFT",
    "Usb": "USB",
    "Ota": "OTA",
    "Mqtt": "MQTT",
    "Wifi": "Wi-Fi",
    "Tcp": "TCP",
    "Udp": "UDP",
    "Http": "HTTP",
    "Https": "HTTPS",
    "Url": "URL",
    "Json": "JSON",
    "Pcm": "PCM",
    "Mac": "MAC",
    "Pir": "PIR",
    "Imu": "IMU",
    "Nfc": "NFC",
    "Rfid": "RFID",
    "Pn532": "PN532",
    "Rc522": "RC522",
    "E131": "E1.31",
    "Uln2003": "ULN2003",
    "Esp32": "ESP32",
    "Esp8266": "ESP8266",
    "Esphome": "ESPHome",
    "Rp2040": "RP2040",
    "Bk72Xx": "BK72xx",
    "Rtl87Xx": "RTL87xx",
    "Ln882X": "LN882x",
    "Esp32C3": "ESP32-C3",
    "Esp32S2": "ESP32-S2",
    "Esp32S3": "ESP32-S3",
    "Esp32H2": "ESP32-H2",
    "Esp32C5": "ESP32-C5",
    "Esp32C6": "ESP32-C6",
    "Esp32C61": "ESP32-C61",
    "Esp32P4": "ESP32-P4",
}


def _name_from_stem(stem: str) -> str:
    """Title-case a stem with acronyms restored (``pwm`` -> ``PWM``); the no-link fallback."""
    name = stem.replace("_", " ").title()
    for k, v in _ACRONYM_NORMALISATIONS.items():
        # Word-boundary replace so "Pwm" -> "PWM" but "Pwms" doesn't
        # accidentally match.
        name = re.sub(rf"\b{re.escape(k)}\b", v, name)
    return name


def _resolve_name(component_id: str, stem: str, doc_name: str | None) -> str:
    """Produce a human label for the component.

    Preference order:
      1. The link text from the ``See also`` footer (e.g.
         "DHT Temperature+Humidity Sensor").
      2. A title-cased version of the stem with hardware acronyms
         normalised back to their canonical capitalisation.
    """
    if doc_name:
        return doc_name
    return _name_from_stem(stem)


# Category overrides for non-platform components — matches the legacy
# catalog so existing UI groupings stay stable. The "core" group is
# the union of (a) ESPHome's own infrastructure (api, wifi, logger,
# ...), (b) target-platform components (esp32, esp8266, ...), and
# (c) device-wide config keys that aren't really components but show
# up as top-level YAML blocks (substitutions, packages, globals,
# external_components, ...). The frontend's "Add core configuration"
# dialog is a thin filter on category=core, so this list defines what
# the user sees there.
_CATEGORY_OVERRIDES: dict[str, ComponentCategory] = {
    # Core ESPHome infrastructure
    "esphome": ComponentCategory.CORE,
    "wifi": ComponentCategory.CORE,
    "api": ComponentCategory.CORE,
    "ota": ComponentCategory.CORE,
    "logger": ComponentCategory.CORE,
    "mqtt": ComponentCategory.CORE,
    "web_server": ComponentCategory.CORE,
    "captive_portal": ComponentCategory.CORE,
    "safe_mode": ComponentCategory.CORE,
    "time": ComponentCategory.CORE,
    "network": ComponentCategory.CORE,
    "ethernet": ComponentCategory.CORE,
    "mdns": ComponentCategory.CORE,
    "improv_serial": ComponentCategory.CORE,
    "debug": ComponentCategory.CORE,
    "preferences": ComponentCategory.CORE,
    # Networking / web infrastructure that's auto-pulled by other
    # core components (ota.http_request → http_request,
    # web_server → web_server_base, etc.). Keeping them tagged
    # `core` lets the dependency-satisfaction filter on the core
    # dialog pass the parent OTA / web entries that depend on them.
    "http_request": ComponentCategory.CORE,
    "web_server_base": ComponentCategory.CORE,
    "web_server_idf": ComponentCategory.CORE,
    "socket": ComponentCategory.CORE,
    "async_tcp": ComponentCategory.CORE,
    # Target platform components (esp32, esp8266, ...) — these are
    # also tagged via `is_target_platform` introspection, but listing
    # them explicitly here makes the override authoritative.
    "esp32": ComponentCategory.CORE,
    "esp8266": ComponentCategory.CORE,
    RP2_CANONICAL_PLATFORM: ComponentCategory.CORE,
    "bk72xx": ComponentCategory.CORE,
    "rtl87xx": ComponentCategory.CORE,
    "ln882x": ComponentCategory.CORE,
    "nrf52": ComponentCategory.CORE,
    "host": ComponentCategory.CORE,
    # Device-wide config keys (not really "components" — they don't
    # have C++ implementations — but they live at the top level of
    # YAML alongside real components).
    "substitutions": ComponentCategory.CORE,
    "packages": ComponentCategory.CORE,
    "external_components": ComponentCategory.CORE,
    "dashboard_import": ComponentCategory.CORE,
    "globals": ComponentCategory.CORE,
    # Bus / transport components
    "i2c": ComponentCategory.BUS,
    "spi": ComponentCategory.BUS,
    "uart": ComponentCategory.BUS,
    "one_wire": ComponentCategory.BUS,
    "modbus": ComponentCategory.BUS,
    "canbus": ComponentCategory.BUS,
    # Automation primitives
    "script": ComponentCategory.AUTOMATION,
    "interval": ComponentCategory.AUTOMATION,
}


def _infer_misc_category(top_key: str) -> ComponentCategory:
    """Category for a non-platform component: its override, else ``misc``."""
    return _CATEGORY_OVERRIDES.get(top_key, ComponentCategory.MISC)


# ---------------------------------------------------------------------------
# Narrow ESPHome introspection
# ---------------------------------------------------------------------------
#
# The pre-built schema bundle doesn't surface three things we still want:
#
#   - multi_conf: whether a component can appear more than once in YAML
#   - platform_defaults: per-target-platform default values (cv.SplitDefault)
#   - supported_platforms: which target chips a component can be used on
#
# We pull these directly from the installed ``esphome`` package. When
# ``esphome`` isn't available (CI without the dep), introspection is a
# no-op and the catalog ships without those fields populated.

# Target-platform component ids — components named after a chip family
# that act as the "platform" entry in YAML. ``rp2040`` is the deprecated
# alias of ``rp2``; both stay listed so a dependency on either surfaces,
# and ``_expand_libretiny`` folds the emitted key onto ``rp2``.
_TARGET_PLATFORMS: frozenset[str] = frozenset(
    {
        "esp32",
        "esp8266",
        RP2_ALIAS_PLATFORM,
        RP2_CANONICAL_PLATFORM,
        "bk72xx",
        "rtl87xx",
        "ln882x",
        "nrf52",
        "host",
    }
)

# Network-transport components — every device picks exactly one. Their
# combined ``AUTO_LOAD`` closure (see ``_implicit_dependencies``)
# determines which "interface" components ESPHome will resolve
# automatically regardless of which transport the user picked.
_NETWORK_TRANSPORTS: frozenset[str] = frozenset({"wifi", "ethernet", "openthread", "host"})


def _resolve_auto_load(raw_auto_load: Any, platform: str | None = None) -> list[str]:
    """
    Resolve a possibly-callable ``AUTO_LOAD`` to a list, else ``[]``.

    A callable is invoked with *platform* as the target platform (default
    none, so platform-gated extras drop out and only the unconditional
    auto-loads come through); failures (raise or non-list) fall back to ``[]``.
    """
    if callable(raw_auto_load):
        try:
            from esphome.const import KEY_CORE, KEY_TARGET_PLATFORM
            from esphome.core import CORE

            # Force (not setdefault) the requested state for the call, then
            # restore so resolution can't leak CORE state between calls.
            core = CORE.data.setdefault(KEY_CORE, {})
            had_platform = KEY_TARGET_PLATFORM in core
            prev_platform = core.get(KEY_TARGET_PLATFORM)
            core[KEY_TARGET_PLATFORM] = platform
            try:
                raw_auto_load = raw_auto_load()
            finally:
                if had_platform:
                    core[KEY_TARGET_PLATFORM] = prev_platform
                else:
                    core.pop(KEY_TARGET_PLATFORM, None)
        except Exception:
            raw_auto_load = []
    return list(raw_auto_load) if isinstance(raw_auto_load, list) else []


@cache
def _auto_loaded_dependencies(
    domain: str, stem_or_key: str, platform: str | None = None
) -> tuple[str, ...]:
    """
    ``DEPENDENCIES`` contributed by a component's ``AUTO_LOAD`` closure.

    ``AUTO_LOAD`` lives on the platform manifest for ``<domain>.<stem>``
    entries and on the component manifest for bare ones; callables resolve
    against *platform*. The auto-loaded components themselves are always
    present so they never become dependencies; only what *they* require
    does. Empty when ``esphome`` isn't importable.
    """
    loader = _get_esphome_loader()
    if loader is None:
        return ()

    def _manifest(name: str, *, platform_of: str = "") -> Any:
        try:
            if platform_of:
                return loader.get_platform(platform_of, name)
            return loader.get_component(name)
        except Exception as exc:
            _LOGGER.debug("auto-load closure: can't load %s: %s", name, exc)
            return None

    root = _manifest(stem_or_key, platform_of=domain)
    if root is None:
        return ()
    collected: list[str] = []
    seen: set[str] = set()
    queue = [name for name in _resolve_auto_load(root.auto_load, platform) if isinstance(name, str)]
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        seen.add(current)
        manifest = _manifest(current)
        if manifest is None:
            continue
        collected.extend(
            dep for dep in getattr(manifest, "dependencies", None) or [] if isinstance(dep, str)
        )
        queue.extend(
            name
            for name in _resolve_auto_load(manifest.auto_load, platform)
            if isinstance(name, str)
        )
    # A dep that is itself auto-loaded is always present — never a dependency.
    # Nor is the component its own: modbus auto-loads modbus_client, which
    # depends back on modbus. A platform entry's stem names its hub, a real dep.
    present = seen if domain else seen | {stem_or_key}
    return tuple(dict.fromkeys(dep for dep in collected if dep and dep not in present))


def _upgrade_stamp_only_refinements(
    refined_types: dict[tuple[str, ...], RefinedType],
    platform_manifests: list[Any],
) -> dict[tuple[str, ...], RefinedType]:
    """Upgrade stamp-only hub entries a platform refines with a real type.

    The keep-first platform merge would otherwise let a type-less
    ``templatable`` stamp block the typed refinement at the same path.
    """
    for path, value in list(refined_types.items()):
        if value.type:
            continue
        for platform_manifest in platform_manifests:
            typed = _collect_refined_types(platform_manifest).get(path)
            if typed is not None and typed.type:
                refined_types[path] = typed._replace(templatable=True)
                break
    return refined_types


def _collect_bleed_keys(
    merged_ranges: dict[tuple[str, ...], tuple[int | float, int | float]],
    merged_refined: dict[tuple[str, ...], RefinedType],
    platform_manifests_by_domain: list[tuple[str, Any]],
) -> tuple[
    dict[str, dict[tuple[str, ...], tuple[int | float, int | float] | None]],
    dict[str, dict[tuple[str, ...], RefinedType | None]],
]:
    """Per-domain paths whose platform range / refinement differs from the merge, mapped to its own."""
    range_bleed: dict[str, dict[tuple[str, ...], tuple[int | float, int | float] | None]] = {}
    refined_bleed: dict[str, dict[tuple[str, ...], RefinedType | None]] = {}
    for domain, platform_manifest in platform_manifests_by_domain:
        keys = _platform_field_keys([platform_manifest])
        platform_ranges = _collect_field_ranges(platform_manifest)
        bled = {
            path: platform_ranges.get(path)
            for path in merged_ranges
            if path in keys and platform_ranges.get(path) != merged_ranges[path]
        }
        if bled:
            range_bleed[domain] = bled
        platform_refined = _collect_refined_types(platform_manifest)
        refined_bled = {
            path: platform_refined.get(path)
            for path in merged_refined
            if path in keys and platform_refined.get(path) != merged_refined[path]
        }
        if refined_bled:
            refined_bleed[domain] = refined_bled
    return range_bleed, refined_bleed


def _shed_range_bleed(
    field_ranges: dict[tuple[str, ...], tuple[int | float, int | float]],
    range_bleed: dict[tuple[str, ...], tuple[int | float, int | float] | None],
) -> dict[tuple[str, ...], tuple[int | float, int | float]]:
    """Drop shed hub ranges, substituting the platform's own where it has one."""
    return {k: v for k, v in field_ranges.items() if k not in range_bleed} | {
        k: v for k, v in range_bleed.items() if v is not None
    }


def _shed_refined_bleed(
    refined_types: dict[tuple[str, ...], RefinedType],
    refined_bleed: dict[tuple[str, ...], RefinedType | None],
) -> dict[tuple[str, ...], RefinedType]:
    """Drop shed hub refinements, substituting the platform's own where it has one."""
    return {k: v for k, v in refined_types.items() if k not in refined_bleed} | {
        k: v for k, v in refined_bleed.items() if v is not None
    }


def introspect_component(component_id: str) -> dict[str, Any]:
    """
    Return ``{multi_conf, is_target_platform, platform_defaults, refined_types, auto_load}``.

    Best-effort: returns an empty dict when ``esphome`` isn't importable
    or the component module can't be loaded.

    ``auto_load`` is ESPHome's list of components pulled in whenever this
    one is configured. A callable (config-dependent) declaration is
    resolved best-effort by calling it; if that raises, the list is empty
    and callers stay conservative.
    """
    if not component_id:
        return {}
    loader = _get_esphome_loader()
    if loader is None:
        return {}
    try:
        manifest = loader.get_component(component_id)
    except Exception:
        return {}
    if manifest is None:
        return {}
    # ``component_id`` for the platform-style entries the catalog
    # passes us is a bare stem (``mcp3008``) — domain stripping
    # happens at the caller. The bare manifest's ``config_schema``
    # is the parent component's, which doesn't carry the platform-
    # specific fields (``reference_voltage``, etc.). Walk the
    # platform manifests too so unit-coerced validators on those
    # fields get refined like the bus-component ones.
    platform_manifests_by_domain = _enumerate_platform_manifests_by_domain(loader, component_id)
    platform_manifests = [pm for _domain, pm in platform_manifests_by_domain]

    manifest_multi_conf = bool(getattr(manifest, "multi_conf", False))
    # Platform-domain blocks (sensor:, ota:, …) are - platform: lists whose
    # items the block rule can't address by component key; a multi_conf
    # component's own list form is handled by the block rule.
    platform_domain = bool(getattr(manifest, "is_platform_component", False))
    _classify_rename_pairs(
        component_id, _collect_rename_keys(manifest), platform_domain=platform_domain
    )
    _classify_channel_colors_folds(component_id, manifest, platform_manifests_by_domain)
    for domain, platform_manifest in platform_manifests_by_domain:
        _classify_rename_pairs(component_id, _collect_rename_keys(platform_manifest), domain=domain)

    auto_load: list[str] = _resolve_auto_load(manifest.auto_load)

    # Bare manifest results take precedence (``setdefault`` keep-first);
    # platform-manifest results fill in fields that only exist on the
    # platform schema (e.g. ``sensor.debug.psram``'s ``cv.only_on_esp32``
    # gate lives on the ``debug.sensor`` manifest, not the bare
    # ``debug`` one).
    def merge_from_platforms(
        collect: Callable[[Any], dict[tuple[str, ...], Any]],
    ) -> dict[tuple[str, ...], Any]:
        merged = collect(manifest)
        for platform_manifest in platform_manifests:
            for path, value in collect(platform_manifest).items():
                merged.setdefault(path, value)
        return merged

    merged_ranges = merge_from_platforms(_collect_field_ranges)
    refined_types = _upgrade_stamp_only_refinements(
        merge_from_platforms(_collect_refined_types), platform_manifests
    )
    component_gates = merge_from_platforms(_collect_component_gates)
    platform_constraints = merge_from_platforms(_collect_platform_constraints)
    field_ranges = _drop_machine_derived_ranges(component_id, dict(merged_ranges))
    inclusive_groups = merge_from_platforms(_collect_inclusive_groups)
    required_groups = merge_from_platforms(_collect_required_groups)
    list_fields = merge_from_platforms(_collect_list_fields)
    registry_members = merge_from_platforms(_collect_registry_members)
    typed_defaults = merge_from_platforms(_collect_typed_defaults)

    # Merged hub and sibling signals must not bleed onto fields a platform
    # domain types differently; platform builds shed them (``build_component_entry``).
    field_range_bleed_keys, refined_bleed_keys = _collect_bleed_keys(
        merged_ranges, refined_types, platform_manifests_by_domain
    )

    model_variance = _collect_model_variance_by_domain(
        manifest, platform_manifests_by_domain, component_id
    )

    return {
        "multi_conf": manifest_multi_conf,
        "is_target_platform": bool(getattr(manifest, "is_target_platform", False)),
        "platform_defaults": _collect_platform_defaults(manifest),
        "platform_constraints": platform_constraints,
        "root_frameworks": {
            domain: frameworks
            for domain, item in [("", manifest), *platform_manifests_by_domain]
            if (
                frameworks := _root_frameworks(
                    getattr(item, "config_schema", None),
                    component_id=f"{domain}.{component_id}" if domain else component_id,
                )
            )
            is not None
        },
        "field_ranges": field_ranges,
        "field_range_bleed_keys": field_range_bleed_keys,
        "refined_bleed_keys": refined_bleed_keys,
        "refined_types": refined_types,
        "component_gates": component_gates,
        "inclusive_groups": inclusive_groups,
        "required_groups": required_groups,
        "list_fields": list_fields,
        "registry_members": registry_members,
        "typed_defaults": typed_defaults,
        "model_variance": model_variance,
        "auto_load": auto_load,
    }


def _audit_catalog_for_unit_mismatches(catalog: list[dict]) -> None:
    """Warn on float/integer entries whose ``default_value`` doesn't parse.

    Runs after the catalog is built. Catches the silent-bug class
    that prompted the ``FLOAT_WITH_UNIT`` work in the first place:
    a ``cv.<unit_coerced>`` validator the live-introspection walker
    didn't recognise (because ESPHome added a new one upstream, or
    the validator was wrapped in a way ``classify`` can't see
    through). The schema-bundle types these entries ``"float"`` /
    ``"integer"`` based on their post-coerce runtime, but their
    ``default_value`` is a unit-suffixed string the frontend's
    number input won't accept.

    Surfacing as a sync-time WARNING gives actionable telemetry:
    ``float_with_unit`` validators are discovered automatically, so a
    hit here is usually a hand-rolled validator that needs a
    ``_NON_INTROSPECTABLE_UNITS`` entry before users hit the silent-
    validation failure on the affected fields.
    """
    mismatches: list[tuple[str, str, str]] = []
    for component in catalog:
        for path, entry in _walk_entries(component.get("config_entries") or []):
            if entry.get("type") not in ("float", "integer"):
                continue
            default = entry.get("default_value")
            if not isinstance(default, str):
                continue
            try:
                float(default)
            except ValueError:
                mismatches.append(
                    (component["id"], ".".join(path), default),
                )
    if not mismatches:
        return
    _LOGGER.warning(
        "Catalog audit: %d float/integer entries have non-numeric string "
        "defaults — likely a unit-coerced cv.* validator the introspection "
        "walker didn't recognise. The frontend's number input will reject "
        "these defaults as NaN. If it's a hand-rolled (non-closure) "
        "validator, add it to _NON_INTROSPECTABLE_UNITS in "
        "script/sync_components.py.",
        len(mismatches),
    )
    for component_id, dotted_path, default in mismatches:
        _LOGGER.warning("  %s.%s = %r", component_id, dotted_path, default)


def _audit_catalog_for_pin_metadata(catalog: list[dict]) -> None:
    """
    Warn on ``pin`` entries the introspection derived no metadata for.

    Coverage signal for the pin-constraint derivation: a pin field with
    neither ``pin_mode`` nor ``pin_features`` means the walker found no
    ``gpio_*_pin_schema`` closure or capability validator on it — a new
    ESPHome pin-validator shape, a renamed field, or a genuinely
    unconstrained pin. Surfacing it as a sync-time WARNING turns an
    uncovered component into telemetry instead of a silent no-op.
    """
    # Without esphome introspection every pin field is expectedly uncovered
    # (the lean / esphome-less install path), so the audit would be pure noise.
    if _get_esphome_loader() is None:
        return
    uncovered: list[tuple[str, str]] = []
    for component in catalog:
        for path, entry in _walk_entries(component.get("config_entries") or []):
            if entry.get("type") != "pin":
                continue
            if entry.get("pin_mode") or entry.get("pin_features"):
                continue
            uncovered.append((component["id"], ".".join(path)))
    if not uncovered:
        return
    _LOGGER.warning(
        "Catalog audit: %d pin entries have no derived pin_mode/pin_features "
        "— the introspection walker found no gpio_*_pin_schema closure or "
        "capability validator. Either a new ESPHome pin-validator shape "
        "(_pin_constraint_from_validator needs to learn it) or a genuinely "
        "unconstrained pin.",
        len(uncovered),
    )
    for component_id, dotted_path in uncovered:
        _LOGGER.warning("  %s.%s", component_id, dotted_path)


def _walk_entries(
    entries: list[dict],
    parent_path: tuple[str, ...] = (),
) -> Iterable[tuple[tuple[str, ...], dict]]:
    """Yield (dotted-path, entry) for every entry in *entries*.

    Recurses into NESTED groups and MAP value templates so the audit
    covers every entry the catalog actually ships. ``parent_path`` is
    threaded through so leaf yields carry the full path the user
    sees in YAML — e.g. ``("api", "actions", "service")`` rather than
    just ``("service",)`` — which is essential when multiple
    components share a key like ``rate`` or ``size``: the warning
    has to point at the specific instance.
    """
    for entry in entries:
        path = (*parent_path, entry["key"])
        yield path, entry
        # Both NESTED groups and MAP value templates (built via
        # ``_build_map_value_template``) carry their inner schema
        # under ``config_entries``. Walk both so the audit doesn't
        # silently miss unit-coerced defaults inside e.g.
        # ``api.actions.<user_key>.<float-with-string-default>``.
        inner = entry.get("config_entries") if entry.get("type") in ("nested", "map") else None
        if inner:
            yield from _walk_entries(inner, path)


def _enumerate_platform_manifests(loader: Any, stem: str) -> list[Any]:
    """Return platform-specific manifests for *stem*.

    A multi-platform component (e.g. ``mcp3008`` ships a sensor and
    an output) keeps its platform-specific schemas in
    ``esphome.components.<stem>.<domain>``. ``loader.get_platform``
    fetches each one; missing combinations return ``None`` and we
    skip them. Best-effort — exceptions are swallowed so one bad
    platform manifest can't tank the whole sync.

    Iterates ``_PLATFORM_DOMAINS`` (the same set the catalog walk
    already uses for schema-keyed platform entries) so a domain
    derived from the schema bundle automatically covers the
    introspection walk too — no parallel list. Sorted so the
    catalog output is deterministic across runs — frozenset
    iteration is hash-randomised per process and would otherwise
    flip refinement results between syncs when two platform
    manifests refine the same path differently (the
    ``setdefault`` keep-first downstream picks whichever domain
    came up first).
    """
    return [pm for _domain, pm in _enumerate_platform_manifests_by_domain(loader, stem)]


def _enumerate_platform_manifests_by_domain(loader: Any, stem: str) -> list[tuple[str, Any]]:
    """``(domain, manifest)`` pairs for *stem*'s platform schemas (sorted)."""
    out: list[tuple[str, Any]] = []
    for domain in sorted(_PLATFORM_DOMAINS):
        try:
            platform_manifest = loader.get_platform(domain, stem)
        except Exception:  # noqa: S112 — best-effort: missing platform combos are normal
            continue
        if platform_manifest is None:
            continue
        out.append((domain, platform_manifest))
    return out


def _get_esphome_loader() -> Any:
    """Lazy import ``esphome.loader``; cache the (success or failure) result."""
    if _ESPHOME_LOADER_CACHE["resolved"]:
        return _ESPHOME_LOADER_CACHE["module"]
    _ESPHOME_LOADER_CACHE["resolved"] = True
    try:
        from esphome import loader
        from esphome.const import KEY_CORE, KEY_TARGET_PLATFORM
        from esphome.core import CORE

        # usb_uart (and any component evaluating a platform-gated schema at
        # import time) reads CORE.is_esp32; without a target_platform slot the
        # lookup raises KeyError and introspection silently drops the component.
        CORE.data.setdefault(KEY_CORE, {}).setdefault(KEY_TARGET_PLATFORM, None)

        _ESPHOME_LOADER_CACHE["module"] = loader
        _LOGGER.info("esphome introspection enabled (esphome.loader importable)")
    except Exception:
        _ESPHOME_LOADER_CACHE["module"] = None
        _LOGGER.warning(
            "esphome.loader not importable — multi_conf, platform_defaults, "
            "supported_platforms will be empty"
        )
    return _ESPHOME_LOADER_CACHE["module"]


_ESPHOME_LOADER_CACHE: dict[str, Any] = {"resolved": False, "module": None}


def _is_json_safe(value: Any) -> bool:
    """Return True iff *value* is a primitive JSON-encodable scalar."""
    return isinstance(value, (str, int, float, bool)) or value is None


# Default values for config-entry fields. Anything matching one of
# these is stripped from the serialized JSON so the output stays close
# to the size of the previous mashumaro-based catalog (which omitted
# defaults via ``serialization_strategy``).
_ENTRY_DEFAULTS: dict[str, Any] = {
    "description": None,
    "required": False,
    "default_value": None,
    "platform_defaults": None,
    "supported_platforms": [],
    "options": None,
    "allow_custom_value": False,
    "range": None,
    "multi_value": False,
    "maybe_key": None,
    "templatable": False,
    "depends_on": None,
    "depends_on_value": None,
    "depends_on_value_not": None,
    "depends_on_component": None,
    "references_component": None,
    "references_class": None,
    "pin_features": [],
    "pin_mode": None,
    "advanced": False,
    "hidden": False,
    "help_link": None,
    "translation_key": None,
    "translation_params": None,
    "config_entries": None,
    "platform_type": None,
    "group": None,
    "required_groups": [],
    "registry": None,
}

_COMPONENT_DEFAULTS: dict[str, Any] = {
    "docs_url": "",
    "image_url": "",
    "dependencies": [],
    "multi_conf": False,
    "supported_platforms": [],
    "provides": [],
    "provides_id_paths": {},
    "id_classes": [],
    "id_classes_by_variant": {},
    "config_entries": [],
    "required_groups": [],
    "bus_constraints": {},
}


def _strip_defaults(component: dict) -> dict:
    """Drop fields equal to their dataclass default to slim the JSON."""
    out: dict[str, Any] = {}
    for k, v in component.items():
        if k in _COMPONENT_DEFAULTS and v == _COMPONENT_DEFAULTS[k]:
            continue
        if k == "config_entries" and v:
            out[k] = [_strip_entry_defaults(e) for e in v]
            continue
        out[k] = v
    return out


# A prerelease schema points its docs links at beta.esphome.io / next.esphome.io
# — in docs_url, help_link, and markdown links embedded in description text. The
# catalog tracks beta but must link to the canonical, stable docs host.
_PRERELEASE_DOCS_HOST_RE = re.compile(r"https://(?:beta|next)\.esphome\.io/")


def _canonicalize_docs_hosts(obj: Any) -> Any:
    """Recursively rewrite prerelease beta/next esphome.io URLs to esphome.io in a JSON tree."""
    if isinstance(obj, str):
        return _PRERELEASE_DOCS_HOST_RE.sub("https://esphome.io/", obj)
    if isinstance(obj, list):
        return [_canonicalize_docs_hosts(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _canonicalize_docs_hosts(v) for k, v in obj.items()}
    return obj


# Components the dashboard renders YAML-only (mirrors the frontend's
# ``YAML_ONLY_SECTIONS``): no structured form is ever shown, so their per-id
# body is dead weight. lvgl's recursive widget tree is ~14 MB — suppress the
# config_entries so the wheel doesn't carry a body nothing fetches.
_YAML_ONLY_COMPONENT_IDS: frozenset[str] = frozenset({"lvgl"})


def _suppress_yaml_only_body(component: dict) -> dict:
    """Drop a YAML-only component's config_entries (the body the UI never renders)."""
    if component["id"] in _YAML_ONLY_COMPONENT_IDS:
        return {**component, "config_entries": []}
    return component


def _emit_split_catalog(catalog: list[dict], version: str) -> None:
    """
    Write the catalog as ``components.index.json`` + per-id body files.

    The index carries every field the catalog UI's list / search /
    filter paths reference; the per-id bodies under
    ``definitions/components/<id>.json`` carry the full
    ``config_entries`` tree the detail-view fetches on demand.

    Crash-safety is best-effort; this is a build-time tool. Both
    outputs land at sibling temp paths first so a Ctrl-C
    mid-serialize never overwrites the live catalog. The bodies
    dir swap (rmtree old + rename next) has a sub-millisecond
    window where the dir is absent; the index is written via
    ``os.replace`` so its swap is atomic. Between the bodies swap
    and the index swap, the live index briefly points at the old
    id set against the new bodies; the runtime loader handles
    that gracefully (missing body files log a warning, new ids
    aren't yet listed), so a reader landing in that window
    degrades rather than crashes.
    """
    catalog = _canonicalize_docs_hosts(catalog)
    next_bodies = _OUTPUT_BODIES_DIR.parent / "components.next"
    prepare_next_bodies_dir(next_bodies)

    for component in catalog:
        cid = component["id"]
        stripped = _strip_defaults(_suppress_yaml_only_body(component))
        emit_body_with_roundtrip(
            stripped, cid, next_bodies, ComponentCatalogEntry, log_label="Component"
        )

    # Serialize the new index to a sibling temp so a partial
    # write can't leave the live file truncated. orjson keeps the
    # wheel size in check; indented stdlib json was ~39 MB on the
    # monolithic file vs ~19 MB packed here, ~600 KB off the
    # wheel after deflate.
    index_payload = {
        "esphome_schema_version": version,
        "components": [_strip_index_defaults(c) for c in catalog],
    }
    swap_split_catalog_in(
        next_bodies=next_bodies,
        live_bodies=_OUTPUT_BODIES_DIR,
        index_payload=index_payload,
        live_index=_OUTPUT_INDEX_FILE,
    )
    _LOGGER.info("Wrote %d body files to %s", len(catalog), _OUTPUT_BODIES_DIR)
    _LOGGER.info("Wrote %s", _OUTPUT_INDEX_FILE)


# Each automations sub-catalog: (json_key, full_model, slim_model).
# Ordered so the per-type subdir creation runs the same way every run.
_AUTOMATIONS_SUBCATALOGS: list[tuple[str, type, type]] = [
    ("triggers", AutomationTrigger, AutomationTriggerIndex),
    ("actions", AutomationAction, AutomationActionIndex),
    ("conditions", AutomationCondition, AutomationConditionIndex),
    ("light_effects", LightEffect, LightEffectIndex),
    ("filters", Filter, FilterIndex),
]


def _emit_split_automations_catalog(automations: dict[str, Any], version: str) -> None:
    """Write the split automations catalog: index + per-type bodies.

    Layout:

    - ``definitions/automations.index.json`` carrying the slim
      ``AutomationCatalogIndex`` shape (picker fields only).
    - ``definitions/automations/<type>/<id>.json`` for each entry,
      one file per (trigger / action / condition / light_effect /
      filter, id) pair. The per-type subdir avoids id collisions
      across types — the same id can legitimately exist as both
      an action and a trigger in ESPHome.

    Crash-safety + roundtrip-validation + traversal guard all
    mirror ``_emit_split_catalog`` via the shared
    ``emit_body_with_roundtrip`` /
    ``swap_split_catalog_in`` helpers.
    """
    automations = _canonicalize_docs_hosts(automations)
    next_bodies = _AUTOMATIONS_BODIES_DIR.parent / "automations.next"
    prepare_next_bodies_dir(next_bodies)

    index_payload: dict[str, Any] = {"esphome_schema_version": version}
    for type_key, full_cls, slim_cls in _AUTOMATIONS_SUBCATALOGS:
        type_subdir = next_bodies / type_key
        type_subdir.mkdir()
        slim_entries: list[dict[str, Any]] = []
        for entry in automations.get(type_key, []):
            emit_body_with_roundtrip(
                entry,
                entry["id"],
                type_subdir,
                full_cls,
                log_label=f"Automation {type_key}",
            )
            # Build the slim index dict by round-tripping through
            # the slim model — drops fields that aren't in the
            # slim picker shape and validates the slim contract
            # against the same source dict.
            slim_src = entry
            if type_key == "actions":
                count = len(entry.get("config_entries") or [])
                form_editable = count <= _MAX_FORM_CONFIG_ENTRIES
                if not form_editable:
                    _LOGGER.info(
                        "Flagging action %s form_editable=False (%d config entries)",
                        entry["id"],
                        count,
                    )
                slim_src = {**entry, "form_editable": form_editable}
            slim_entries.append(slim_cls.from_dict(slim_src).to_dict())
        index_payload[type_key] = slim_entries

    swap_split_catalog_in(
        next_bodies=next_bodies,
        live_bodies=_AUTOMATIONS_BODIES_DIR,
        index_payload=index_payload,
        live_index=_AUTOMATIONS_INDEX_FILE,
    )
    _LOGGER.info(
        "Wrote %d automation body files to %s",
        sum(len(automations.get(k, [])) for k, *_ in _AUTOMATIONS_SUBCATALOGS),
        _AUTOMATIONS_BODIES_DIR,
    )
    _LOGGER.info("Wrote %s", _AUTOMATIONS_INDEX_FILE)


def _strip_index_defaults(component: dict) -> dict:
    """Slim form of ``_strip_defaults`` for the index file.

    Drops the per-field ``config_entries`` and ``required_groups``
    trees (they live in the body files) and the same default-equal
    fields ``_strip_defaults`` would have dropped.
    """
    out: dict[str, Any] = {}
    for k, v in component.items():
        if k in _INDEX_DROP_FIELDS:
            continue
        if k in _COMPONENT_DEFAULTS and v == _COMPONENT_DEFAULTS[k]:
            continue
        out[k] = v
    return out


def _strip_entry_defaults(entry: dict) -> dict:
    """Recursive variant of ``_strip_defaults`` for ConfigEntry dicts."""
    out: dict[str, Any] = {}
    for k, v in entry.items():
        if k in _ENTRY_DEFAULTS and v == _ENTRY_DEFAULTS[k]:
            continue
        if k == "config_entries" and v:
            out[k] = [_strip_entry_defaults(e) for e in v]
            continue
        out[k] = v
    return out


def _templatable_inner(node: Any) -> Any | None:
    """Return the plain-side validator inside a ``cv.templatable`` closure, else None."""
    qualname = getattr(node, "__qualname__", "") or ""
    if not qualname.startswith("templatable."):
        return None
    if getattr(node, "__module__", "") != "esphome.config_validation":
        return None
    return _hidden_schema(node)


def _is_extractor_closure(node: Any) -> bool:
    """Report whether *node* is a callable whose code references ``SCHEMA_EXTRACT``."""
    code = getattr(node, "__code__", None)
    return code is not None and "SCHEMA_EXTRACT" in code.co_names


def _hidden_schema(node: Any) -> Any | None:
    """
    Return the schema a ``@schema_extractor`` closure yields for ``SCHEMA_EXTRACT``, else None.

    Only callables whose code references ``SCHEMA_EXTRACT`` are probed;
    repeated probes of one closure return one object.
    """
    return _probe_hidden_schema(node) if _is_extractor_closure(node) else None


@cache
def _probe_hidden_schema(node: Any) -> Any | None:
    """
    Probe *node* with the ``SCHEMA_EXTRACT`` sentinel, once per closure.

    A wrapper closure builds a fresh schema per call (validate_triggers
    extends its base each time), which would defeat the walker's
    (id, path) dedupe and re-expand recursive schemas (lvgl)
    combinatorially without the cache.
    """
    from esphome.schema_extractors import SCHEMA_EXTRACT

    try:
        return node(SCHEMA_EXTRACT)
    except Exception:
        return None


def _delegated_schema(node: Any) -> Any | None:
    """Return the sole module-level ``vol.Schema`` a plain wrapper references, else None."""
    code = getattr(node, "__code__", None)
    if code is None:
        return None
    globs = getattr(node, "__globals__", {})
    found: vol.Schema | None = None
    for name in code.co_names:
        value = globs.get(name)
        if not isinstance(value, vol.Schema) or value is found:
            continue
        if found is not None:
            return None
        found = value
    return found


def _unwrap_schema_to_dict(node: Any) -> dict | None:
    """
    Peel ``vol.Schema`` / ``vol.All`` / ``vol.Any`` wrappers to the underlying dict, or None.

    Compound validators (``vol.All`` / ``vol.Any``) get their ``.schema``
    attribute set during voluptuous compilation to the *outer* ``Schema``
    being compiled — not the inner sub-schema — via
    ``_WithSubValidators.__voluptuous_compile__``; following it on a
    compiled tree leads back to the outer schema, so the walker silently
    stops descending into nested ``vol.All`` values like ``wifi.eap``.
    Prefer the ``validators`` tuple (the source of truth on compound
    validators), falling back to ``.schema`` for plain ``vol.Schema``.
    Wrapper closures peel only to a ``vol.Schema`` result.
    """
    for _ in range(8):
        if isinstance(node, dict):
            return node
        inner = getattr(node, "validators", None)
        if inner:
            next_node = next(
                (v for v in inner if isinstance(v, dict) or hasattr(v, "schema")),
                None,
            )
            if next_node is None:
                return None
            node = next_node
            continue
        if hasattr(node, "schema"):
            node = node.schema
            continue
        if _is_extractor_closure(node):
            hidden = _probe_hidden_schema(node)
            # Schema-only: a hidden extract can be a non-schema — cv.enum
            # yields its bare value mapping, which the dict branch above
            # would walk as config keys.
            if isinstance(hidden, vol.Schema):
                node = hidden
                continue
            return None
        delegated = _delegated_schema(node)
        if delegated is not None:
            node = delegated
            continue
        return None
    return None


def _ensure_list_item_validator(node: Any) -> Any | None:
    """Return the item validator of a ``cv.ensure_list`` node (or one wrapped in ``vol.All``)."""
    # Deliberately shallow (node + one vol.All level) — a transitive walk like
    # _search_validator_graph could surface an ensure_list buried in an
    # unrelated sub-field and descend its items at the wrong path.
    # Type-strict: a codegen ``MockObj`` answers any getattr and any index with
    # another ``MockObj``, so unpacking its ``validators`` never ends.
    validators = getattr(node, "validators", None)
    inner = validators if isinstance(validators, (list, tuple)) else ()
    for candidate in (node, *inner):
        qualname = getattr(candidate, "__qualname__", "") or ""
        if qualname.startswith("ensure_list."):
            try:
                return _closure_nonlocals(candidate).get("user")
            except (TypeError, ValueError):
                return None
    return None


def _list_item_schema(node: Any) -> Any | None:
    """Return the item schema of a ``cv.ensure_list`` node (peeling ``cv.templatable``), or None."""
    return _ensure_list_item_validator(_templatable_inner(node) or node)


def _same_path_branches(node: Any) -> list[Any]:
    """Return the sub-schemas a dict-less *node* holds at its own path."""
    # A ``cv.typed_schema`` is a closure, not a ``vol.*`` wrapper, so
    # ``_unwrap_schema_to_dict`` can't peel it. Descend each per-type
    # branch at the same path (typed variants flatten in YAML and add
    # no path segment) so the collectors reach variant-only fields
    # like ethernet's ``clock_speed``.
    branches = _typed_branch_schemas(node)
    out = list(branches.values()) if branches else []
    # ``cv.ensure_list(...)`` is also a closure, not a ``vol.*`` wrapper. The
    # typed search is transitive, so the item wrapper it reaches through still
    # needs its own visit.
    item = _list_item_schema(node)
    return out if item is None else [*out, item]


def _walk_schema_keys(
    schema: Any,
    visit: Callable[[Any, str, Any, tuple[str, ...]], None],
) -> None:
    """
    Walk *schema* and call ``visit(key, key_name, val, path)`` per dict entry.

    Common kernel for the introspection collectors that need to
    visit every ``cv.Optional(...)`` / ``cv.Required(...)`` entry
    in a ``CONFIG_SCHEMA`` (and its nested sub-schemas):

    - peels ``vol.Schema`` / ``vol.All`` / ``vol.Any`` wrappers to
      find the underlying ``dict``,
    - dedupes by ``id()`` so cyclic schemas can't loop,
    - bails at depth 6 so a misbehaving recursive schema can't
      blow the stack,
    - swallows exceptions so one bad component manifest can't
      tank the whole sync.

    Each collector hands in a ``visit`` callback that records its
    domain-specific signal (per-platform defaults, refined type,
    platform constraint) on the ``out`` dict it owns.

    Revisit-dedupe is keyed by ``(id, path)``, not bare ``id`` — a
    sub-schema shared between two fields must be visited at both paths
    or whichever comes second is silently shadowed.

    ``cv.ensure_list`` item schemas are walked at the same path (the
    catalog keys list-item fields under the list field itself, e.g.
    ``(uart, stop_bits)``).
    """
    visited: set[tuple[int, tuple[str, ...]]] = set()

    def walk(node: Any, path: tuple[str, ...], depth: int) -> None:
        if depth > 6:
            return
        candidate = _unwrap_schema_to_dict(node)
        if candidate is None:
            for branch in _same_path_branches(node):
                walk(branch, path, depth + 1)
            return
        marker = (id(candidate), path)
        if marker in visited:
            return
        visited.add(marker)
        for key, val in candidate.items():
            key_name = key.schema if hasattr(key, "schema") else str(key)
            sub_path = (*path, key_name)
            visit(key, key_name, val, sub_path)
            walk(val, sub_path, depth + 1)

    # Best-effort: don't tank the whole sync if one component
    # manifest's schema is misshapen. Log at debug level so we can
    # tell whether a missing introspection result is "schema didn't
    # constrain that key" or "walker crashed silently."
    try:
        walk(schema, (), 0)
    except Exception:
        _LOGGER.debug("schema walk aborted on %r", schema, exc_info=True)


_NOT_A_LIST = object()


def _branch_quantifier(validator: Any) -> Callable[[Iterable[object]], bool]:
    """
    Return ``all`` for a ``vol.Any`` union, ``any`` otherwise.

    A ``vol.Any`` value satisfies a per-branch property only when *every*
    branch does (a scalar-or-list union is not a list; a scalar-or-mapping
    union is not a mapping); a ``vol.All`` value is constrained as soon as
    *one* branch carries it.
    """
    return all if isinstance(validator, vol.Any) else any


def _list_element(validator: Any) -> Any:
    """
    Element validator of a list, or ``_NOT_A_LIST``.

    A bare ``[item]`` and a ``vol.All`` carrying a list branch (one list
    branch constrains the value to a list) resolve to the item. A ``vol.Any``
    union only counts as a list when *every* branch is a list — a
    scalar-or-list union (``vol.Any(str, [str])``) keeps its scalar form and
    must not be forced into a list-only editor.
    """
    if isinstance(validator, list):
        return validator[0] if validator else None
    branches = getattr(validator, "validators", None)
    if not branches:
        return _NOT_A_LIST
    elements = [_list_element(b) for b in branches]
    present = [e for e in elements if e is not _NOT_A_LIST]
    if _branch_quantifier(validator)(e is not _NOT_A_LIST for e in elements):
        return present[0]
    return _NOT_A_LIST


def _validates_mapping(validator: Any) -> bool:
    """
    Report whether *validator* validates a YAML mapping (a list-of-dicts element).

    A ``vol.Any`` union is a mapping only when *every* branch is one — a
    scalar-or-mapping union (``Any(int, time_period)``, whose ``time_period``
    branch carries a ``{days, hours, ...}`` dict form) stays a scalar list.
    Checked before the ``.schema`` fallback: a compiled compound validator's
    ``.schema`` points at the outer schema, not the branch.
    """
    if isinstance(validator, dict):
        return True
    branches = getattr(validator, "validators", None)
    if branches:
        return _branch_quantifier(validator)(_validates_mapping(b) for b in branches)
    return isinstance(getattr(validator, "schema", None), dict)


def _is_list_validator(validator: Any) -> bool:
    """
    Report whether *validator* is a *scalar* voluptuous list — bare ``[item]`` or ``vol.All`` wrapping one.

    ESPHome marks a field ``is_list`` in the schema bundle only when it
    flows through ``cv.ensure_list``; a raw ``[item]`` (often inside
    ``cv.All([item], extra)`` — ``on_multi_click``'s ``timing``,
    ``esp32_camera``'s ``data_pins``) bypasses that path, so the bundle
    types it as a scalar. A list whose element is itself a *mapping*
    (``demo``'s entity lists) is excluded: ``multi_value`` on a scalar
    type would render one text input per dict, so it's left as the bundle
    typed it rather than mislabelled.
    """
    element = _list_element(validator)
    if element is _NOT_A_LIST:
        return False
    return not _validates_mapping(element)


def _collect_platform_defaults(manifest: Any) -> dict[tuple[str, ...], dict[str, Any]]:
    """Walk the live ``CONFIG_SCHEMA`` for ``cv.SplitDefault`` keys.

    Returns ``{key_path: {platform: default_value}}`` keyed by tuple
    paths so nested fields can be looked up unambiguously. When the
    component has no schema (rare), returns an empty dict.
    """
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}

    out: dict[tuple[str, ...], dict[str, Any]] = {}

    def visit(key: Any, _key_name: str, _val: Any, path: tuple[str, ...]) -> None:
        if not isinstance(key, vol.Optional):
            return
        factories = getattr(key, "_defaults", None)
        if not isinstance(factories, dict):
            return
        per_platform: dict[str, Any] = {}
        for plat, factory in factories.items():
            try:
                value = factory() if callable(factory) else factory
            except Exception:  # noqa: S112 — best-effort default extraction
                continue
            if value is vol.UNDEFINED or not _is_json_safe(value):
                continue
            # The catalog keys on ``rp2``; a legacy ``SplitDefault``
            # spelled with the rp2040 alias must fold onto it or the
            # resolver never matches (see models/boards.py).
            per_platform[normalize_platform(str(plat))] = value
        if per_platform:
            # Sorted: upstream builds some SplitDefaults from a set of variants.
            out[path] = dict(sorted(per_platform.items()))

    _walk_schema_keys(schema, visit)
    return out


class RefinedType(NamedTuple):
    """Type recovered from a runtime validator, with type-specific extras.

    ``unit_options`` is populated only for ``float_with_unit`` entries —
    the unit picker the frontend renders alongside the numeric input.
    Other types ignore it.
    """

    type: str
    unit_options: list[str] | None = None
    display_format: str | None = None
    templatable: bool = False
    duration_min_unit: str | None = None
    drop_options: bool = False
    option_suffix: str | None = None


# Stamp-only refinement: the union is templatable but no plain branch
# classifies, so the bundle's typing stands.
_TEMPLATABLE_ONLY = RefinedType("")

# The bundle's enum values are schema-extractor placeholders the validator
# itself rejects (light ``color``'s "CSS color name"); drop them as options.
_PLACEHOLDER_OPTIONS = RefinedType("", drop_options=True)


# IoT-relevant subset of ``cv.METRIC_SUFFIXES`` (which spans 1e-30..1e30).
# Base ("") first so ``unit_options[0]`` is the canonical un-prefixed form;
# ``µ`` not ``u`` (both 1e-6, only the SI form is shown).
_COMMON_METRIC_PREFIXES = ["", "n", "µ", "m", "k", "M", "G"]

# Unit symbols (casefolded) that don't take SI prefixes; everything else
# defaults to metric. Not derivable from the regex (every float_with_unit
# carries the same prefix group), and keyed on the unit so a new validator
# reusing these symbols needs no code change.
_NON_METRIC_UNITS = frozenset({"fps", "°", "deg", "db", "dbm"})

# Unit-coerced validators ESPHome builds WITHOUT a float_with_unit closure
# (inline-regex ``validate_bytes``, hand-rolled ``temperature*``, the bare
# ``%``-strip in ``percentage_int``), so there's no regex to introspect; the
# only hand-maintained unit lists.
_NON_INTROSPECTABLE_UNITS: dict[str, list[str]] = {
    "validate_bytes": ["B", "kB", "MB", "GB"],
    "temperature": ["°C", "°F", "K"],
    "temperature_delta": ["°C", "°F", "K"],
    # Canonical mireds first (cv.color_temperature stores mireds; "6500 K" coerces).
    "color_temperature": ["mireds", "K"],
    # Suffix-only, no rescale: "50%" == 50. cv.percentage (0-1 float) rescales
    # and must never be listed here.
    "percentage_int": ["%"],
}

# Normalisation applied to every discovered unit symbol. Only matters for
# the ohm: esphome's regex lists U+2126 OHM SIGN, which NFC folds to the
# canonical U+03A9 GREEK CAPITAL OMEGA (what a user types); a no-op for the rest.
_UNIT_NORMALIZATION: Literal["NFC"] = "NFC"


@cache
def _require_non_introspectable_units(cv: Any) -> dict[str, list[str]]:
    """Return the hand-maintained unit lists; a validator missing from *cv* fails the sync."""
    missing = [name for name in _NON_INTROSPECTABLE_UNITS if getattr(cv, name, None) is None]
    if missing:
        # SystemExit so the per-file blanket ``except Exception`` in
        # ``build_catalog`` can't swallow it into a gutted-but-green sync.
        raise SystemExit(
            f"hand-maintained unit validators gone from esphome: {missing} — "
            "renamed upstream? Update _NON_INTROSPECTABLE_UNITS."
        )
    return dict(_NON_INTROSPECTABLE_UNITS)


def _extract_validator_units(validator: Any) -> list[str] | None:
    """Pull the unit option list out of a ``cv.float_with_unit`` validator.

    Inspects the closure cells produced by ``float_with_unit``: a
    compiled ``re.Pattern`` whose final optional group is the base-unit
    alternation. Combined with ``cv.METRIC_SUFFIXES`` (for prefix-able
    validators) we recover the full picker list — no hand-maintained
    mapping that goes stale on the next ESPHome release.
    """
    try:
        from esphome import config_validation as cv
    except Exception:
        return None
    closure = getattr(validator, "__closure__", None) or ()
    pattern = None
    for cell in closure:
        contents = cell.cell_contents
        if isinstance(contents, re.Pattern):
            pattern = contents
            break
    if pattern is None:
        return None
    # The validator's regex ends with a final group capturing the
    # base unit(s) — usually ``(Hz|HZ|hz)?`` for ``cv.frequency``
    # but sometimes ``(m)$`` (no ``?``) for ``cv.distance``. Match
    # the last parenthesized group anchored to ``$``; this avoids
    # false-matching earlier ``(\w*?)`` capture groups in the
    # mantissa-and-prefix prefix.
    match = re.search(r"\(([^)]+)\)\??\$", pattern.pattern)
    if not match:
        return None
    raw_alternatives = [
        unicodedata.normalize(_UNIT_NORMALIZATION, alt) for alt in match.group(1).split("|") if alt
    ]
    raw_alternatives = _unit_shaped_alternatives(raw_alternatives, match.group(1))
    if not raw_alternatives:
        return None
    # Prefer an alternative containing uppercase letters when one
    # exists — esphome regexes list lowercase first (``v``) for
    # case-insensitive matching, but the user-facing canonical
    # form for SI units uses the uppercase symbol (``V``, ``Hz``).
    # Without this preference we'd populate ``unit_options`` with
    # lowercase ``v`` / ``hz`` etc.
    canonical = next(
        (alt for alt in raw_alternatives if any(c.isupper() for c in alt)),
        raw_alternatives[0],
    )
    raw_alternatives = [canonical, *(a for a in raw_alternatives if a != canonical)]
    if any(a.casefold() in _NON_METRIC_UNITS for a in raw_alternatives):
        # Distinct units (FPS vs Hz, dB vs dBm), not a prefixable base:
        # return the casefold-deduped alternatives, canonical first. Check
        # every alternative, not just canonical, so an order change can't
        # misroute (framerate stays fixed even if ``Hz`` wins canonical).
        seen: set[str] = set()
        units: list[str] = []
        for alt in raw_alternatives:
            key = alt.casefold()
            if key in seen:
                continue
            seen.add(key)
            units.append(alt)
        return units
    # Default: metric prefixes on the canonical base unit.
    base_unit = raw_alternatives[0]
    metric_suffixes = getattr(cv, "METRIC_SUFFIXES", {"": 1.0})
    return [
        f"{prefix}{base_unit}" for prefix in _COMMON_METRIC_PREFIXES if prefix in metric_suffixes
    ]


def _unit_shaped_alternatives(alternatives: list[str], group: str) -> list[str]:
    r"""
    Filter *alternatives* to unit-shaped spellings, warning when all are dropped.

    A unitless validator (``cv.float_with_unit("device factor", "")``) has no
    unit group, so the regex search lands on the mantissa's ``(\w*?)``
    fragment; that known signature drops silently, anything else warns.
    """
    unit_shaped = [a for a in alternatives if _SUFFIX_UNIT_RE.match(a)]
    if not unit_shaped and alternatives != [r"\w*?"]:
        _LOGGER.warning("unit alternation %r has no unit-shaped spelling; picker dropped", group)
    return unit_shaped


# What a unit symbol may look like: short, no whitespace, unit charset
# only ("steps/s", "steps/s^2").
_SUFFIX_UNIT_RE = re.compile(r"^[A-Za-z°µΩ%][A-Za-z0-9°µΩ%/^*()]{0,15}$")


def _derive_suffix_units(validator: Any) -> list[str] | None:
    """
    Units of a hand-rolled ``"<float> <unit>"`` suffix validator, else None.

    Recovers what the closure introspection and ``cv.<name>`` tables can't
    see (stepper's ``validate_speed``). Every accepted spelling ships,
    tuple order (canonical) first, so any YAML spelling still parses.
    """
    code = getattr(validator, "__code__", None)
    if code is None:
        return None
    # Suffix candidates survive in the code constants. The const-tuple gate
    # is what keeps this pass from calling arbitrary unclassified validators.
    candidates = [
        s
        for const in code.co_consts
        if isinstance(const, tuple)
        for s in const
        if isinstance(s, str) and _SUFFIX_UNIT_RE.match(s)
    ]
    # A validator that accepts arbitrary text would pass every suffix probe;
    # require it to reject an unknown unit before trusting any acceptance.
    if not candidates or _probe_number(validator, "5nosuchunitxyz") is not None:
        return None
    bare = _probe_number(validator, "5")
    units: list[str] = []
    for unit in dict.fromkeys(candidates):
        with_unit = _probe_number(validator, f"5{unit}")
        if with_unit is None:
            continue
        # A suffix that rescales the bare form (as5600's "5°" → raw counts)
        # is a conversion, not a display unit. When the bare form doesn't
        # parse there is no bare YAML to misdisplay, so the magnitude gate
        # applies only when both forms do.
        if bare is not None and bare != with_unit:
            return None
        units.append(unicodedata.normalize(_UNIT_NORMALIZATION, unit))
    return units or None


def _probe_number(validator: Any, text: str) -> float | None:
    """``validator(text)`` as a float, or ``None`` when it raises or returns non-numeric."""
    try:
        result = validator(text)
    except Exception:
        return None
    if isinstance(result, (int, float)) and not isinstance(result, bool):
        return float(result)
    return None


def _validator_branches_dict_and_list(src: str) -> bool:
    """Report whether *src* tests both ``isinstance(_, dict)`` and ``isinstance(_, list)``."""
    try:
        tree = ast.parse(textwrap.dedent(src))
    except (SyntaxError, ValueError):
        return False
    kinds: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "isinstance"
            and len(node.args) >= 2
        ):
            target = node.args[1]
            names = (
                [target.id]
                if isinstance(target, ast.Name)
                else [e.id for e in getattr(target, "elts", []) if isinstance(e, ast.Name)]
            )
            kinds.update(k for k in ("dict", "list") if k in names)
    return {"dict", "list"} <= kinds


def _is_dict_list_union(validator: Any) -> bool:
    """
    Detect a component validator that accepts a mapping or a list.

    ESPHome's ``cv.ensure_list`` tests the same types to reshape one item into
    a list, so it is excluded by its ``esphome.config_validation`` module, as
    are structural validators (Schema / All / Any) the peel above handles.
    """
    if not callable(validator) or isinstance(validator, vol.Schema):
        return False
    if getattr(validator, "validators", None):
        return False
    module = getattr(validator, "__module__", "") or ""
    if module.startswith("voluptuous") or module == "esphome.config_validation":
        return False
    try:
        src = inspect.getsource(validator)
    except (OSError, TypeError):
        return False
    return _validator_branches_dict_and_list(src)


def _rejects_own_placeholders(validator: Any) -> bool:
    """Return whether *validator*'s schema-extract values all fail its own validation."""
    placeholders = _hidden_schema(validator)
    if not isinstance(placeholders, (list, tuple)) or not placeholders:
        return False
    if not all(isinstance(value, str) for value in placeholders):
        return False
    for value in placeholders:
        try:
            validator(value)
        except vol.Invalid:
            continue
        except Exception:
            return False
        return False
    return True


def _refined_type_tables(cv: Any) -> tuple[dict[int, RefinedType], dict[str, RefinedType]]:
    """Map runtime validator identities / names to refined types.

    The schema bundle already gets ``cv.string`` and ``cv.int_`` right via
    explicit ``type:`` markers; these tables cover the cases where the
    bundle silently emits no type at all.
    """
    # Keyed by id() because some voluptuous validators (notably _Schema
    # subclasses) override __hash__ to be unhashable.
    by_identity: dict[int, RefinedType] = {}
    by_name: dict[str, RefinedType] = {}

    def add(name: str, refined: RefinedType, *attrs: str) -> None:
        by_name[name] = refined
        for a in attrs:
            obj = getattr(cv, a, None)
            if obj is None:
                raise SystemExit(
                    f"refined-type validator cv.{a} is gone — renamed upstream? "
                    "Update _refined_type_tables."
                )
            by_identity[id(obj)] = refined

    add("boolean", RefinedType("boolean"), "boolean")
    add("float_", RefinedType("float"), "float_", "positive_float")
    add("float_range", RefinedType("float"), "float_range")
    # Non-closure unit validators only; real float_with_unit ones are
    # discovered in ``classify`` via ``__qualname__``.
    for validator_name, units in _require_non_introspectable_units(cv).items():
        add(
            validator_name,
            RefinedType("float_with_unit", unit_options=units),
            validator_name,
        )
    add("icon", RefinedType("icon"), "icon")
    add("lambda_", RefinedType("lambda"), "lambda_")
    add("returning_lambda", RefinedType("lambda"), "returning_lambda")
    add("mac_address", RefinedType("mac_address"), "mac_address")
    add("hex_int", RefinedType("integer", display_format="hex"), "hex_int")
    return by_identity, by_name


# Precision of a time period no check narrows: every unit is valid.
_UNBOUNDED_DURATION = ""

# ``cv`` validators that accept a time period at any precision.
_UNBOUNDED_DURATION_VALIDATORS = (
    "time_period",
    "time_period_str_unit",
    "time_period_str_colon",
    "time_period_dict",
)


@cache
def _duration_precision_table() -> dict[int, str]:
    """Map the identity of each live ``cv`` time-period validator to its precision."""
    from esphome import config_validation as cv

    units_by_attr = {
        f"time_period_in_{word}_": unit for word, unit in _DURATION_UNIT_BY_PRECISION.items()
    }
    # A plain function wrapping the millisecond check, so there is nothing to peel.
    units_by_attr["update_interval"] = "ms"
    units_by_attr.update(dict.fromkeys(_UNBOUNDED_DURATION_VALIDATORS, _UNBOUNDED_DURATION))
    table: dict[int, str] = {}
    for attr, unit in units_by_attr.items():
        obj = getattr(cv, attr, None)
        if obj is None:
            raise SystemExit(
                f"time-period validator cv.{attr} is gone — renamed upstream? "
                "Update _DURATION_UNIT_BY_PRECISION."
            )
        table[id(obj)] = unit
    return table


def _duration_wrapped_validators(validator: Any) -> tuple[Any, ...]:
    """Return the validators a ``templatable`` / ``All`` / ``Any`` / ``Schema`` wrapper holds."""
    if (inner := _templatable_inner(validator)) is not None:
        return (inner,)
    if isinstance(validator, (vol.All, vol.Any)):
        return tuple(validator.validators)
    inner = getattr(validator, "schema", None)
    if inner is None or inner is validator or isinstance(inner, dict):
        return ()
    return (inner,)


def _duration_precision_of(validator: Any, _depth: int = 0) -> str | None:
    """
    Return a live *validator*'s time-period precision, or None when it is no time period.

    ``_UNBOUNDED_DURATION`` when it accepts every unit. A ``vol.Any`` is as
    permissive as its most permissive branch; a chain is as strict as its check.
    """
    if validator is None or _depth > 8:
        return None
    if (known := _duration_precision_table().get(id(validator))) is not None:
        return known
    found = {
        precision
        for child in _duration_wrapped_validators(validator)
        if (precision := _duration_precision_of(child, _depth + 1)) is not None
    }
    if len(found) > 1 and not isinstance(validator, vol.Any):
        # A chain's precision check narrows the time period it wraps.
        found.discard(_UNBOUNDED_DURATION)
    if not found:
        return None
    return found.pop() if len(found) == 1 else _UNBOUNDED_DURATION


def _duration_min_unit_of(validator: Any) -> str | None:
    """Return the finest unit a live time-period *validator* accepts, or None when unbounded."""
    return _duration_precision_of(validator) or None


def _refined_type_by_name(
    validator: Any, qualname: str, by_name: dict[str, RefinedType]
) -> RefinedType | None:
    """Match a closure or partial to the longest table name its own name contains."""
    lowered = (getattr(validator, "__name__", None) or qualname).lower()
    key = max((k for k in by_name if k in lowered), key=len, default=None)
    refined = by_name[key] if key is not None else None
    if refined is None or refined.type != "float_with_unit" or not refined.unit_options:
        return refined
    # A unit picker named like a unit-coerced validator (cv.temperature_unit)
    # accepts a bare unit; a coercer rejects one, so any raise keeps the refinement.
    try:
        validator(refined.unit_options[0])
    except Exception:
        return refined
    _LOGGER.debug(
        "%s accepts bare unit %r; treating it as a unit picker", lowered, refined.unit_options[0]
    )
    return None


def _with_duration_min_unit(refined: RefinedType | None, validator: Any) -> RefinedType | None:
    """Return *refined* carrying *validator*'s time-period precision, when it has one."""
    unit = _duration_min_unit_of(validator)
    if unit is None:
        return refined
    return (refined or RefinedType("time_period"))._replace(duration_min_unit=unit)


def _collect_refined_types(manifest: Any) -> dict[tuple[str, ...], RefinedType]:
    """Walk the live ``CONFIG_SCHEMA`` to recover types the schema lost."""
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}
    return _refined_types_in_schema(schema)


def _refined_types_in_schema(  # noqa: C901
    schema: Any,
) -> dict[tuple[str, ...], RefinedType]:
    """Recover ``{key_path: RefinedType}`` from a live voluptuous *schema*.

    The pre-built schema collapses many ``cv.boolean`` / ``cv.float_`` /
    ``cv.icon`` / ``cv.lambda_`` validators into bare strings. By
    inspecting the actual voluptuous validators we can promote those
    fields back to the right type; the named tuple carries ``type`` plus
    per-type extras (e.g. ``unit_options`` for ``float_with_unit``).
    """
    from esphome import config_validation as cv

    by_identity, by_name = _refined_type_tables(cv)

    out: dict[tuple[str, ...], RefinedType] = {}

    def classify_branches(validator: Any) -> RefinedType | None:
        inner = getattr(validator, "validators", None) or ()
        is_union = isinstance(validator, vol.Any) and len(inner) > 1
        if not is_union:
            flag = False
            for v in inner:
                t = classify(v)
                if t is None:
                    continue
                if not t.type:
                    # Stamp-only (a nested lambda union): keep looking for
                    # the chain's real type and carry the flag onto it.
                    flag = True
                    continue
                return t._replace(templatable=t.templatable or flag) if flag else t
            return _TEMPLATABLE_ONLY if flag else None
        # A lambda branch in a value union (``cv.Any(returning_lambda,
        # date_time)``) must not claim the field's type — the plain form
        # is the primary YAML shape — but it marks the field templatable
        # so the lambda toggle renders. Every branch is inspected: the
        # lambda may sit after the branch that types the field.
        plain: RefinedType | None = None
        lambda_seen = False
        for v in inner:
            t = classify(v)
            if t is None:
                continue
            if t.type == "lambda":
                lambda_seen = True
            elif plain is None:
                plain = t
        if not lambda_seen:
            return plain
        return (plain or _TEMPLATABLE_ONLY)._replace(templatable=True)

    def classify(validator: Any) -> RefinedType | None:
        # An enum whose live mapping keys / one_of values are all real
        # ints validates the bare-int YAML form; the bundle stringifies
        # the keys so the entry lands ``string`` and every select pick
        # re-serializes quoted (#2272). String-keyed enums (cc1101's
        # ``cv.enum({"8": ...})`` rejects a bare ``8``) stay unrefined.
        refined = (
            by_identity.get(id(validator))
            or _unit_suffixed_enum_refined_type(validator)
            or _int_enum_refined_type(validator)
            or (_PLACEHOLDER_OPTIONS if _rejects_own_placeholders(validator) else None)
        )
        if refined is not None:
            return refined
        # Some validators are wrapped (vol.All chains, partials, or
        # ``cv.templatable`` closures); peel down to find the inner. A
        # ``cv.ensure_list`` scalar item types its multi_value entry.
        if (inner := _templatable_inner(validator)) is not None:
            t = classify(inner)
        elif (
            not isinstance(validator, vol.Any)
            and (item := _ensure_list_item_validator(validator)) is not None
        ):
            # Never on a union: a lambda-or-list ``vol.Any`` belongs to
            # the branch logic below, which keeps the lambda toggle.
            t = classify(item)
        else:
            t = classify_branches(validator)
        if t is not None:
            return t
        # ``cv.float_with_unit`` returns a closure whose ``__name__``
        # is the generic ``"validator"`` (too noisy to substring-
        # match) but whose ``__qualname__`` carries the factory
        # name. Detect that shape and pull units straight from the
        # closure — handles platform-style entries (``sensor.mcp3008.
        # reference_voltage``, ``esp32_camera.idle_framerate``) the
        # name-by-name registration loop missed because they weren't
        # bound back to a top-level ``cv.<name>`` attribute.
        qualname = getattr(validator, "__qualname__", "") or ""
        if _is_float_with_unit(validator):
            units = _extract_validator_units(validator)
            if units:
                return RefinedType("float_with_unit", unit_options=units)
        if (t := _refined_type_by_name(validator, qualname, by_name)) is not None:
            return t
        # Last resort: component-local suffix strippers (stepper's
        # ``validate_speed``) that no table can bind (#2056).
        units = _derive_suffix_units(validator)
        if units:
            return RefinedType("float_with_unit", unit_options=units)
        return None

    def visit(_key: Any, _key_name: str, val: Any, path: tuple[str, ...]) -> None:
        t = _with_duration_min_unit(classify(val), val)
        if t is not None:
            out[path] = t
        elif _is_dict_list_union(val):
            out[path] = RefinedType("unknown")

    _walk_schema_keys(schema, visit)
    return out


@cache
def _target_platform_names() -> frozenset[str]:
    """Chip platform ids from esphome's ``Platform`` enum; empty if unimportable."""
    try:
        from esphome.const import Platform
    except Exception:
        return frozenset()
    return frozenset(p.value for p in Platform)


def _requires_component_name(validator: Any) -> str | None:
    """Canonical component name of a bare ``cv.requires_component`` validator, else None."""
    qualname = getattr(validator, "__qualname__", "") or ""
    if not qualname.startswith("requires_component."):
        return None
    if getattr(validator, "__module__", "") != "esphome.config_validation":
        return None
    try:
        comp = _closure_nonlocals(validator).get("comp")
    except ValueError:
        comp = None
    if isinstance(comp, str) and comp:
        # ``str()`` canonicalizes ``Platform`` StrEnum members.
        return str(comp)
    return None


def _requires_component_gate(validator: Any) -> str | None:
    """
    Component name from a ``cv.requires_component`` validator chain, else None.

    Peels ``vol.All`` wrappers; the first non-chip gate in chain order wins.
    """
    comp = _requires_component_name(validator)
    if comp is not None and comp not in _target_platform_names():
        return comp
    for inner in getattr(validator, "validators", None) or ():
        gate = _requires_component_gate(inner)
        if gate is not None:
            return gate
    return None


def _only_with_names(key: Any) -> list[str] | None:
    """Canonical required-component names of a ``cv.OnlyWith`` key marker, else None."""
    if type(key).__name__ != "OnlyWith":
        return None
    if getattr(type(key), "__module__", "") != "esphome.config_validation":
        return None
    component = getattr(key, "_component", None)
    names = component if isinstance(component, list) else [component]
    # ``str()`` canonicalizes ``Platform`` StrEnum members.
    return [str(name) for name in names if isinstance(name, str) and name]


def _only_with_gate(key: Any) -> str | None:
    """
    Component gating a ``cv.OnlyWith`` key marker, else None.

    A list value requires every named component; the gate is the first
    non-chip name (chip gating belongs to ``supported_platforms``).
    """
    names = _only_with_names(key)
    if names is None:
        return None
    chips = _target_platform_names()
    return next((name for name in names if name not in chips), None)


def _only_with_platforms(key: Any) -> frozenset[str] | None:
    """Chip names a ``cv.OnlyWith`` key marker requires, else None."""
    names = _only_with_names(key)
    if names is None:
        return None
    chips = _target_platform_names()
    return frozenset(name for name in names if name in chips) or None


def _collect_component_gates(manifest: Any) -> dict[tuple[str, ...], str]:
    """
    Walk the live ``CONFIG_SCHEMA`` for cross-component gates.

    Recovers what the schema bundle drops: ``cv.requires_component``
    validator wrappers and ``cv.OnlyWith`` key markers. A container whose
    every child carries one identical gate inherits it (the bare key has
    nothing to introspect).
    """
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}
    out: dict[tuple[str, ...], str] = {}
    visited: list[tuple[str, ...]] = []

    def visit(key: Any, _key_name: str, val: Any, path: tuple[str, ...]) -> None:
        visited.append(path)
        gate = _only_with_gate(key) or _requires_component_gate(val)
        if gate is not None:
            out[path] = gate

    _walk_schema_keys(schema, visit)

    visited_set = set(visited)
    by_parent: dict[tuple[str, ...], list[tuple[str, ...]]] = {}
    for path in visited:
        if len(path) > 1:
            by_parent.setdefault(path[:-1], []).append(path)
    # Deepest parents first so an inherited gate can cascade upward.
    for parent, kids in sorted(by_parent.items(), key=lambda kv: -len(kv[0])):
        if parent in out or parent not in visited_set:
            continue
        gates = {out.get(kid) for kid in kids}
        if len(gates) == 1 and (gate := next(iter(gates))) is not None:
            out[parent] = gate
    return out


class ModelField(NamedTuple):
    """One field's shape under one model: requiredness + live default."""

    required: bool
    default: Any


class ModelVariance(NamedTuple):
    """Per-model field facts introspected from a model-driven CONFIG_SCHEMA."""

    models: tuple[str, ...]
    fields: dict[str, dict[str, ModelField]]
    model_key: str = "model"


@contextlib.contextmanager
def _quiet_logging() -> Iterator[None]:
    """Suppress WARNING-and-below process-wide within the block."""
    # esphome components log under bare domain names (``getLogger("mipi_spi")``),
    # so per-logger scoping can't target them.
    previous = logging.root.manager.disable
    logging.disable(logging.WARNING)
    try:
        yield
    finally:
        logging.disable(previous)


@cache
def _mipi_extractor_identity() -> tuple[CodeType, str] | None:
    """Return the extractor wrapper's code object + the mipi package file, None without esphome."""
    try:
        from esphome.components import mipi
    except ImportError:
        return None
    try:
        wrapper = mipi.model_schema_extractor({}, lambda config: {})(lambda config: config)
    except Exception as err:
        raise SystemExit(
            f"model_schema_extractor rejected the identity probe ({err}); "
            "update _mipi_extractor_identity for the new signature."
        ) from err
    return wrapper.__code__, mipi.__file__


def _collect_model_variance(manifest: Any, component_id: str) -> ModelVariance | None:
    """
    Per-model field facts for a mipi ``model_schema_extractor`` CONFIG_SCHEMA, else None.

    Unrecognised model-driven closures land in ``_UNHANDLED_MODEL_DRIVEN``.
    """
    schema = getattr(manifest, "config_schema", None)
    code = getattr(schema, "__code__", None)
    if code is None:
        return None
    identity = _mipi_extractor_identity()
    if identity is None or code is not identity[0]:
        # Canary: a model-driven closure shape, or any unknown schema closure
        # defined in the mipi package (survives a freevar rename).
        model_driven = "models" in code.co_freevars and "model_schema" in code.co_freevars
        from_mipi = identity is not None and code.co_filename == identity[1]
        if model_driven or from_mipi:
            _UNHANDLED_MODEL_DRIVEN.add(component_id)
        return None
    import esphome.config_validation as cv
    from esphome.const import CONF_MODEL

    nonlocals = _closure_nonlocals(schema)
    models = sorted(nonlocals["models"])
    model_schema = nonlocals["model_schema"]
    extra = nonlocals["extra"] or {}
    fields: dict[str, dict[str, ModelField]] = {}
    with _quiet_logging():
        for name in models:
            resolved = _unwrap_schema_to_dict(model_schema({CONF_MODEL: name, **extra}))
            if resolved is None:
                raise SystemExit(
                    f"{component_id}: model {name!r} schema didn't unwrap to a mapping; "
                    "update _collect_model_variance for the new shape."
                )
            for marker in resolved:
                if not isinstance(marker, vol.Marker) or isinstance(marker, cv.GenerateID):
                    continue
                fields.setdefault(str(marker.schema), {})[name] = ModelField(
                    required=isinstance(marker, vol.Required),
                    default=_marker_default(marker, undefined=vol.UNDEFINED),
                )
    return ModelVariance(models=tuple(models), fields=fields, model_key=CONF_MODEL)


def _collect_model_variance_by_domain(
    manifest: Any,
    platform_manifests_by_domain: list[tuple[str, Any]],
    component_id: str,
) -> dict[str, ModelVariance]:
    """Collect model variance per manifest, keyed by domain ("" for the bare one)."""
    return {
        domain: variance
        for domain, candidate in (("", manifest), *platform_manifests_by_domain)
        if (
            variance := _collect_model_variance(
                candidate, f"{domain}.{component_id}" if domain else component_id
            )
        )
        is not None
    }


def _int_enum_refined_type(validator: Any) -> RefinedType | None:
    """Return an ``integer`` refinement iff *validator*'s live enum values are all real ints."""
    values = _extract_enum_values(validator)
    if values and all(type(v) is int for v in values):
        return RefinedType("integer")
    return None


def _unit_suffixed_enum_refined_type(validator: Any) -> RefinedType | None:
    """Return a suffixed ``string`` refinement for a literal-unit validator chained before an int enum."""
    if not isinstance(validator, vol.All):
        return None
    suffix: str | None = None
    for link in validator.validators:
        if suffix is None:
            suffix = _literal_unit_suffix(link)
        elif _int_enum_refined_type(link) is not None:
            return RefinedType("string", option_suffix=suffix)
    return None


# ``cv.float_with_unit``'s pattern is ``<mantissa>`` + this + ``regex_suffix`` + ``$``.
_FLOAT_WITH_UNIT_PREFIX_GROUP = r"\s*(\w*?)"


def _is_float_with_unit(validator: Any) -> bool:
    """Return whether *validator* is a ``cv.float_with_unit`` closure."""
    return "float_with_unit" in (getattr(validator, "__qualname__", "") or "")


def _literal_unit_suffix(validator: Any) -> str | None:
    """
    Return the mandatory literal unit of a ``cv.float_with_unit`` closure, else None.

    An unreadable closure or pattern fails the sync rather than shipping bare options.
    """
    if not _is_float_with_unit(validator):
        return None
    try:
        nonlocals = _closure_nonlocals(validator)
    except ValueError:
        nonlocals = {}
    if nonlocals.get("optional_unit"):
        return None
    pattern = nonlocals.get("pattern")
    source = pattern.pattern if isinstance(pattern, re.Pattern) else ""
    _, sep, tail = source.rpartition(_FLOAT_WITH_UNIT_PREFIX_GROUP)
    if "optional_unit" not in nonlocals or not sep or not tail.endswith("$"):
        # SystemExit so ``build_catalog``'s blanket ``except Exception`` can't swallow it.
        raise SystemExit(
            f"cv.float_with_unit internals changed upstream ({validator!r}); "
            "update _literal_unit_suffix."
        )
    suffix = tail[:-1]
    # A regex group (``(Hz|hz)?``) is a unit picker, not a literal.
    if re.escape(suffix) != suffix or not _SUFFIX_UNIT_RE.match(suffix):
        return None
    return suffix


def _extract_enum_values(validator: Any) -> list[Any] | None:
    """
    Return a ``cv.one_of`` / ``cv.enum`` validator's live values, else None.

    Gated on ``__qualname__`` so no other validator is ever called with
    the ``SCHEMA_EXTRACT`` sentinel.
    """
    qualname = getattr(validator, "__qualname__", "") or ""
    if not qualname.startswith(("one_of.", "enum.")):
        return None
    if getattr(validator, "__module__", "") != "esphome.config_validation":
        return None
    import esphome.config_validation as cv

    try:
        extracted = validator(cv.SCHEMA_EXTRACT)
    except Exception:
        return None
    if isinstance(extracted, (dict, list, tuple)):
        return list(extracted)
    return None


def _closure_nonlocals(func: Any) -> dict[str, Any]:
    """Map *func*'s closure freevar names to values, ``{}`` for a non-closure.

    Reads ``__code__.co_freevars`` / ``__closure__`` directly instead of
    ``inspect.getclosurevars``, whose global/builtin name analysis dominates the
    schema walk. Raises ``ValueError`` on an unbound cell (as ``getclosurevars``
    does); callers suppress it.
    """
    code = getattr(func, "__code__", None)
    closure = getattr(func, "__closure__", None)
    if code is None or not closure:
        return {}
    return {name: cell.cell_contents for name, cell in zip(code.co_freevars, closure, strict=True)}


def _typed_closure_default(node: Any) -> tuple[tuple[str, Any] | None, dict[str, Any]]:
    """Read a ``cv.typed_schema`` validator's ``(typed_key, default)`` + its closure vars.

    The default lives only in the ``default_schema_option`` closure
    freevar — ``cv.typed_schema`` pops it before the schema bundle sees
    it. Returns ``(None, nonlocals)`` for any non-typed / default-less
    node; the ``nonlocals`` feed the traversal into wrapper closures.
    """
    if not (callable(node) and getattr(node, "__closure__", None)):
        return None, {}
    try:
        nonlocals = _closure_nonlocals(node)
    except (TypeError, ValueError):
        return None, {}
    default = nonlocals.get("default_schema_option")
    if "default_schema_option" in nonlocals and default is not None:
        return (str(nonlocals.get("key") or "type"), default), nonlocals
    return None, nonlocals


def _search_validator_graph[ProbeResult](
    node: Any, probe: Callable[[Any], ProbeResult | None]
) -> ProbeResult | None:
    """Return the first non-None ``probe(current)`` across the validator graph from *node*.

    Walks the union of each node's closure freevars, ``.validators`` tuple, and
    ``.schema`` attribute — the nesting ``cv.All`` / ``cv.ensure_list`` /
    ``cv.typed_schema`` use to bury validators — deduping by ``id`` so a cyclic
    schema terminates.
    """
    seen: set[int] = set()
    stack: list[Any] = [node]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        result = probe(current)
        if result is not None:
            return result
        if callable(current) and getattr(current, "__closure__", None):
            with contextlib.suppress(TypeError, ValueError):
                stack.extend(_closure_nonlocals(current).values())
        inner = getattr(current, "validators", None)
        if isinstance(inner, (list, tuple)):
            stack.extend(inner)
        schema = getattr(current, "schema", None)
        if schema is not None and schema is not current:
            stack.append(schema)
    return None


def _typed_branch_schemas(node: Any) -> dict[str, Any] | None:
    """Return a reachable ``cv.typed_schema``'s per-type branch sub-schemas, or None.

    Reads the ``schemas`` freevar — the ``{type_name: sub_schema}`` dict
    ``cv.typed_schema(schemas, ...)`` captures — off the first reachable
    typed_schema closure.
    """
    return _search_validator_graph(node, _typed_schema_variants)


def _typed_schema_variants(node: Any) -> dict[str, Any] | None:
    """Return the ``{type_name: sub_schema}`` dict a ``cv.typed_schema`` closure captures, or None."""
    if not (callable(node) and getattr(node, "__closure__", None)):
        return None
    try:
        schemas = _closure_nonlocals(node).get("schemas")
    except (TypeError, ValueError):
        return None
    return schemas if isinstance(schemas, dict) and schemas else None


def _typed_default_of(node: Any) -> tuple[str, Any] | None:
    """Return ``(typed_key, default_type)`` for a ``cv.typed_schema`` reachable from *node*.

    ``cv.All(cv.ensure_list(...))`` buries the typed validator two closures deep
    (``spi``); ``None`` when no reachable typed_schema has a default.
    """
    return _search_validator_graph(node, lambda current: _typed_closure_default(current)[0])


def _collect_typed_defaults(manifest: Any) -> dict[tuple[str, ...], Any]:
    """Recover a top-level ``cv.typed_schema``'s ``default_type``.

    Returns ``{(typed_key,): default}`` (e.g. ``spi`` →
    ``{("type",): "single"}``) so the applier can mark the discriminator
    optional. The bundle always emits it ``Required`` with no default.

    Surfaces only the first/top-most ``cv.typed_schema`` reachable and
    keys it top-level; a default found on a *nested* typed field is not
    correctly pathed. Harmless because ``_apply_typed_defaults`` only
    applies a default that is one of the matched entry's own options, so
    a nested discriminator's default won't land on an unrelated top-level
    field that happens to share the key name.
    """
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}
    found = _typed_default_of(_hidden_schema(schema) or schema)
    if found is None:
        return {}
    typed_key, default = found
    return {(typed_key,): default}


def _walk_catalog_entries(
    entries: list[dict],
    visit: Callable[[dict, tuple[str, ...]], None],
) -> None:
    """
    Walk *entries* recursively, calling ``visit(entry, path)`` for each.

    Common kernel for the appliers that layer signals from
    introspection onto the in-progress catalog dict — paths are
    tuples of ``entry["key"]`` values matching the keys returned
    by the schema-side collectors. Used by
    ``_apply_platform_defaults``, ``_apply_refined_types``, and
    ``_apply_platform_constraints``.
    """

    def walk(items: list[dict], path: tuple[str, ...]) -> None:
        for entry in items:
            sub_path = (*path, entry["key"])
            visit(entry, sub_path)
            inner = entry.get("config_entries")
            if inner:
                walk(inner, sub_path)

    walk(entries, ())


def _references_own_hub(config_entries: list[dict], stem: str) -> bool:
    """Whether a config var cross-references the entry's own component (``stem``) via use_id."""
    found = False

    def visit(entry: dict, _path: tuple[str, ...]) -> None:
        nonlocal found
        if entry.get("references_component") == stem:
            found = True

    _walk_catalog_entries(config_entries, visit)
    return found


def _referenced_buses(config_entries: list[dict]) -> set[str]:
    """Bus components (``i2c`` / ``spi`` / ``uart`` / ...) a config var cross-references via use_id."""
    buses: set[str] = set()

    def visit(entry: dict, _path: tuple[str, ...]) -> None:
        ref = entry.get("references_component")
        if ref is not None and _CATEGORY_OVERRIDES.get(ref) == "bus":
            buses.add(ref)

    _walk_catalog_entries(config_entries, visit)
    return buses


# Capability validators ESPHome wraps a pin field in when the pin must
# sit on fixed silicon. Keyed on the validator's ``__name__`` so the
# derivation tracks ESPHome's own pin schema across releases instead of
# a hand-maintained per-component table. Bus capabilities
# (i2c/spi/uart/pwm) are deliberately absent: on the supported chips
# those route through the GPIO matrix to (almost) any pin, so the field
# carries a plain ``gpio_*_pin_schema`` and emitting a capability
# requirement would wrongly narrow the board pin dropdown.
_PIN_FEATURE_VALIDATORS: dict[str, PinFeature] = {
    "validate_adc_pin": PinFeature.ADC,
    "validate_touch_pad": PinFeature.TOUCH,
    "valid_dac_pin": PinFeature.DAC,
}


def _pin_feature_from_name(component: str, field_key: str) -> PinFeature | None:
    """
    Resolve a bus pin's capability by naming convention.

    ``PinFeature`` members are ``{bus}_{role}`` (``i2c_sda``, ``uart_tx``);
    bus pins have no silicon validator, so the exact ``{component}_{field}``
    enum match is the only signal.
    """
    role = re.sub(r"_(pin|gpio)$", "", field_key)
    try:
        return PinFeature(f"{component}_{role}")
    except ValueError:
        return None


class _PinConstraint(NamedTuple):
    """Direction + fixed-silicon capabilities derived for one pin field."""

    mode: PinMode | None
    features: tuple[PinFeature, ...]


def _pin_mode_from_closure(validator: Any) -> PinMode | None:
    """Read ``input`` / ``output`` flags off a ``gpio_*_pin_schema`` closure."""
    try:
        default_mode = inspect.getclosurevars(validator).nonlocals.get("default_mode")
    except (TypeError, ValueError):
        return None
    if not isinstance(default_mode, dict):
        return None
    can_input = bool(default_mode.get("input"))
    can_output = bool(default_mode.get("output"))
    if can_input and can_output:
        return PinMode.INPUT_OUTPUT
    if can_output:
        return PinMode.OUTPUT
    if can_input:
        return PinMode.INPUT
    return None


def _merge_pin_modes(a: PinMode | None, b: PinMode | None) -> PinMode | None:
    """Combine two derived modes; any input plus any output ⇒ INPUT_OUTPUT."""
    if a is None or a == b:
        return b if a is None else a
    if b is None:
        return a
    return PinMode.INPUT_OUTPUT


def _pin_constraint_from_validator(node: Any) -> _PinConstraint:
    """
    Derive ``(pin_mode, pin_features)`` from a field's live validator.

    Direction comes from the ``default_mode`` ESPHome's
    ``gpio_*_pin_schema`` closure captures; features from the
    fixed-silicon validators in ``_PIN_FEATURE_VALIDATORS``. Unwraps
    ``vol.All`` / ``vol.Any`` so a composed validator (a DAC pin is
    gpio-output *and* ``valid_dac_pin``) yields both halves. Probes every
    node for the ``default_mode`` closure rather than matching a brittle
    ``__qualname__``, and merges modes order-independently so a composed
    input+output validator resolves to INPUT_OUTPUT. Returns empties when
    *node* isn't a pin validator.
    """
    mode: PinMode | None = None
    features: list[PinFeature] = []
    seen: set[int] = set()
    stack: list[Any] = [node]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        mode = _merge_pin_modes(mode, _pin_mode_from_closure(current))
        feature = _PIN_FEATURE_VALIDATORS.get(getattr(current, "__name__", "") or "")
        if feature is not None and feature not in features:
            features.append(feature)
        stack.extend(getattr(current, "validators", None) or [])
    return _PinConstraint(mode, tuple(features))


def _collect_pin_constraints(
    loader: Any,
    domain: str | None,
    stem: str,
    top_key: str,
) -> dict[tuple[str, ...], _PinConstraint]:
    """
    Walk the component's own live schema for per-pin direction + capability.

    Direction and fixed-silicon features come from the validator; bus
    features (i2c/uart) have no validator and resolve by naming convention
    against ``stem`` (see ``_pin_feature_from_name``). Scoped to
    the exact manifest for this component — platform components resolve
    through ``get_platform(domain, stem)``, bus / hub components through
    ``get_component(top_key)``. Deliberately NOT routed through
    ``introspect_component``'s cross-platform merge: a bare stem like
    ``gpio`` ships both ``binary_sensor.gpio`` (input) and ``output.gpio``
    (output), which collide at path ``("pin",)`` and would stamp one
    direction onto both.
    """
    if loader is None:
        return {}
    try:
        manifest = (
            loader.get_platform(domain, stem)
            if domain in _PLATFORM_DOMAINS
            else loader.get_component(top_key)
        )
    except Exception as err:
        # Import / schema-resolution failure; log so the resulting uncovered
        # pins (flagged by _audit_catalog_for_pin_metadata) are traceable.
        _LOGGER.debug("pin constraints: %s.%s manifest load failed: %s", domain, stem, err)
        return {}
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}

    out: dict[tuple[str, ...], _PinConstraint] = {}

    def visit(_key: Any, _key_name: str, val: Any, path: tuple[str, ...]) -> None:
        constraint = _pin_constraint_from_validator(val)
        feature = _pin_feature_from_name(stem, _key_name)
        if feature is not None and feature not in constraint.features:
            constraint = constraint._replace(features=(*constraint.features, feature))
        if constraint.mode is not None or constraint.features:
            out[path] = constraint

    _walk_schema_keys(schema, visit)
    return out


def _apply_pin_constraints(
    entries: list[dict],
    constraints: dict[tuple[str, ...], _PinConstraint],
) -> None:
    """Stamp derived ``pin_mode`` / ``pin_features`` onto pin entries in place."""
    if not constraints:
        return

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        if entry.get("type") != "pin":
            return
        constraint = constraints.get(path)
        if constraint is None:
            return
        if constraint.mode is not None:
            entry["pin_mode"] = constraint.mode.value
        if constraint.features:
            existing = entry.get("pin_features") or []
            entry["pin_features"] = list(
                dict.fromkeys([*existing, *(f.value for f in constraint.features)])
            )

    _walk_catalog_entries(entries, visit)


# Bus helpers whose ``final_validate_device_schema`` carries literal,
# machine-readable constraints (frequency / baud rate / required pins).
_BUS_FINAL_VALIDATE_HELPERS = frozenset({"i2c", "spi", "uart"})


def _apply_curated_bus_constraints(
    component_id: str, bus_constraints: dict[str, dict[str, Any]]
) -> None:
    """Fill curated constraints for *component_id*; a captured key of the same name wins."""
    curated = _CURATED_BUS_CONSTRAINTS.get(component_id)
    if not curated:
        return
    for bus, kv in curated.items():
        target = bus_constraints.setdefault(bus, {})
        for key, value in kv.items():
            target.setdefault(key, value)


def _collect_bus_constraints(
    loader: Any,
    domain: str | None,
    stem: str,
    top_key: str,
) -> dict[str, dict[str, Any]]:
    """
    Bus requirements a component imposes via ``FINAL_VALIDATE_SCHEMA``.

    Literal kwargs of ``<bus>.final_validate_device_schema(...)``, read
    from the component module's source (ags10 caps i2c at 15kHz).
    """
    if loader is None:
        return {}
    try:
        manifest = (
            loader.get_platform(domain, stem)
            if domain in _PLATFORM_DOMAINS
            else loader.get_component(top_key)
        )
    except Exception as err:
        _LOGGER.debug("bus constraints: %s.%s manifest load failed: %s", domain, stem, err)
        return {}
    module = getattr(manifest, "module", None)
    try:
        src_file = inspect.getsourcefile(module) if module else None
    except TypeError:
        src_file = None
    if not src_file:
        return {}
    return _bus_constraints_from_source(src_file)


@cache
def _bus_constraints_from_source(src_file: str) -> dict[str, dict[str, Any]]:
    """
    Bus constraints from ``FINAL_VALIDATE_SCHEMA``'s ``final_validate_device_schema``.

    Walks the assignment value so a ``cv.All(...)``-wrapped call (mitsubishi_cn105)
    is found, not just a bare right-hand side.
    """
    try:
        tree = ast.parse(Path(src_file).read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        if not any(
            isinstance(t, ast.Name) and t.id == "FINAL_VALIDATE_SCHEMA" for t in node.targets
        ):
            continue
        for call in ast.walk(node.value):
            if not (
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and call.func.attr == "final_validate_device_schema"
                and isinstance(call.func.value, ast.Name)
                and call.func.value.id in _BUS_FINAL_VALIDATE_HELPERS
            ):
                continue
            constraints = _bus_constraint_kwargs(call)
            if constraints:
                out[call.func.value.id] = constraints
    return out


def _bus_constraint_kwargs(call: ast.Call) -> dict[str, Any]:
    """Literal constraint kwargs of one helper call."""
    out: dict[str, Any] = {}
    for kw in call.keywords:
        # ``uart_bus`` renames the id field, it isn't a constraint.
        if kw.arg is None or kw.arg == "uart_bus":
            continue
        try:
            value = ast.literal_eval(kw.value)
        except (ValueError, TypeError, SyntaxError):
            continue
        # ``None`` / ``False`` both mean "unconstrained" (note
        # ``parity=None`` vs the distinct ``parity="NONE"``).
        if value is None or value is False:
            continue
        out[kw.arg] = _normalize_bus_constraint_value(kw.arg, value)
    return out


def _normalize_bus_constraint_value(key: str, value: Any) -> Any:
    """
    Convert unit-suffixed strings ("15khz", "10ms") to plain numbers.

    Raises when esphome is missing or the value doesn't parse; shipping
    a catalog with silently dropped constraints would be worse.
    """
    if not isinstance(value, str):
        return value
    import esphome.config_validation as cv

    if key.endswith("frequency"):
        return cv.frequency(value)
    if key.endswith("timeout"):
        return cv.time_period(value).total_milliseconds
    return value


def _apply_component_gates(
    entries: list[dict],
    gates: dict[tuple[str, ...], str],
) -> None:
    """
    Stamp introspected cross-component gates onto matching entries.

    Explicit ``depends_on_component`` values (overrides, ``default_with``)
    win; the introspected gate only fills the gap.
    """
    if not gates:
        return

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        gate = gates.get(path)
        if gate and not entry.get("depends_on_component"):
            entry["depends_on_component"] = gate

    _walk_catalog_entries(entries, visit)


def _apply_model_variance(
    entries: list[dict],
    variance: ModelVariance | None,
    component_id: str,
) -> None:
    """
    Correct per-model requiredness the representative-model dump flattened.

    Top-level entries only. A field whose requiredness varies splits into
    ``depends_on: model`` gated twins; a default that varies is scrubbed.
    """
    if variance is None or not variance.fields:
        return
    model_entry = next((e for e in entries if e["key"] == variance.model_key), None)
    if model_entry is None:
        raise SystemExit(
            f"{component_id}: model-driven schema without a {variance.model_key!r} catalog entry"
        )
    options = [o["value"] for o in model_entry.get("options") or []]
    if set(options) != set(variance.models):
        raise SystemExit(
            f"{component_id}: bundle model options {sorted(options)} != introspected "
            f"models {list(variance.models)}; the schema bundle and the installed "
            "esphome disagree on the model enum."
        )
    for key, per_model in variance.fields.items():
        if key == variance.model_key:
            # The discriminator's own marker; a gate on itself would be circular.
            continue
        index = next((i for i, e in enumerate(entries) if e["key"] == key), None)
        if index is None:
            # Model-specific extras absent from the representative dump have
            # no entry to correct; a required one is a real wizard gap.
            log = _LOGGER.warning if any(f.required for f in per_model.values()) else _LOGGER.info
            log("%s: model-specific field %r has no catalog entry; skipped", component_id, key)
            continue
        if entries[index].get("depends_on"):
            raise SystemExit(
                f"{component_id}: {key!r} is already gated on "
                f"{entries[index]['depends_on']!r}; model variance can't overlay a second gate."
            )
        _apply_field_model_variance(
            entries, index, per_model, list(variance.models), variance.model_key
        )


def _apply_field_model_variance(
    entries: list[dict],
    index: int,
    per_model: dict[str, ModelField],
    models: list[str],
    model_key: str,
) -> None:
    """Rewrite ``entries[index]`` to the introspected per-model requiredness."""
    entry = entries[index]
    present = [m for m in models if m in per_model]
    groups = [
        (required, gate)
        for required in (True, False)
        if (gate := [m for m in present if per_model[m].required is required])
    ]
    defaults = [f.default for f in per_model.values()]
    keep_default = all(d == defaults[0] for d in defaults)
    gated = len(groups) > 1 or len(present) != len(models)
    twins: list[dict] = []
    for required, gate in groups:
        twin = copy.deepcopy(entry)
        twin["required"] = required
        if required:
            twin["advanced"] = False
        if required or not keep_default:
            twin["default_value"] = None
        if gated:
            twin["depends_on"] = model_key
            twin["depends_on_value_any"] = _case_widened_gate_values(gate)
        twins.append(twin)
    entries[index : index + 1] = twins


def _case_widened_gate_values(values: Iterable[str]) -> list[str]:
    """*values* plus their lowercase spellings, order-preserving, deduped."""
    # esphome enums are case-insensitive; ship the lowercase spelling beside
    # the canonical one. Gate matching stays exact; other spellings fall
    # through to esphome validation.
    return list(dict.fromkeys(v for value in values for v in (value.lower(), value)))


def _apply_refined_types(
    entries: list[dict],
    refined: dict[tuple[str, ...], RefinedType],
    owner: str = "",
) -> None:
    """Promote entry types from string → boolean/float/... where known.

    Only acts on entries currently typed ``string`` so we don't
    override the schema's explicit type assignments — EXCEPT for
    ``float_with_unit``, which we always apply because it carries
    extra info (``unit_options``) the schema bundle can't express,
    and ``integer``-typed entries, which keep their type but take a
    refined ``display_format``.
    The schema bundle's ``float`` typing for those entries is
    technically the runtime type after coercion, but the YAML shape
    the user types is a string with a unit suffix; the
    ``float_with_unit`` type captures both halves.

    An ``unknown`` refinement (a mapping-or-list union) is the other
    exception: it overrides any guessed scalar (``float`` included) so
    the field renders YAML-only, but never a structural entry.
    """
    if not refined:
        return

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        new_type = refined.get(path)
        if new_type is None:
            return
        # A lambda-or-plain union renders the lambda toggle beside the
        # plain input; additive only, a bundle-set flag is never cleared.
        if new_type.templatable:
            entry["templatable"] = True
        if new_type.drop_options and entry.pop("options", None):
            _LOGGER.info("Dropping placeholder options on %s %s", owner, ".".join(path))
        if new_type.type:
            _apply_refined_entry_type(entry, new_type)
        if new_type.duration_min_unit and entry.get("type") == "time_period":
            entry["duration_min_unit"] = new_type.duration_min_unit

    _walk_catalog_entries(entries, visit)


def _apply_refined_entry_type(entry: dict, new_type: RefinedType) -> None:
    """Apply one refinement's type to *entry* per the override rules above."""
    if new_type.type == "time_period":
        # Carries only ``duration_min_unit``; never retypes an entry.
        return
    if new_type.option_suffix:
        # The validator rejects the bare number, so every option carries the unit.
        entry["type"] = new_type.type
        _suffix_options(entry, new_type.option_suffix)
    elif new_type.type == "float_with_unit":
        # Always apply — see the caller's docstring. Carries
        # unit_options the schema bundle can't represent.
        entry["type"] = new_type.type
        entry["unit_options"] = list(new_type.unit_options or [])
    elif new_type.type == "unknown":
        # Mapping-or-list union: force YAML-only, but not over a
        # structural entry that already carries a real shape.
        if not entry.get("config_entries"):
            entry["type"] = "unknown"
    elif entry.get("type") == "string":
        if new_type.type == "boolean" and entry.get("options"):
            _merge_boolean_union_options(entry)
        else:
            entry["type"] = new_type.type
            _stamp_display_format(entry, new_type)
    elif entry.get("type") == "integer":
        _stamp_display_format(entry, new_type)


def _suffix_options(entry: dict, suffix: str) -> None:
    """Append *suffix* to every option's value and label."""
    for option in entry.get("options") or []:
        for key in ("value", "label"):
            option[key] = f"{option[key]}{suffix}"


def _stamp_display_format(entry: dict, new_type: RefinedType) -> None:
    """Stamp a refined ``display_format`` unless the entry carries options or one already set."""
    # An options-backed select's values come from the bundle in decimal;
    # a hex stamp would desync the two.
    if (
        new_type.display_format is not None
        and not entry.get("options")
        and not entry.get("display_format")
    ):
        entry["display_format"] = new_type.display_format


def _merge_boolean_union_options(entry: dict) -> None:
    """Fold a boolean refinement into an options entry instead of retyping it.

    A ``cv.Any(cv.boolean, cv.one_of(...))`` union reaches the schema bundle
    as an enum of only the non-boolean values (``zigbee.wipe_on_boot``'s
    ``once``); surface ``true``/``false`` as options beside them so the
    dropdown can express every accepted value.
    """
    options = entry.get("options") or []
    present = {str(option.get("value")).lower() for option in options}
    entry["options"] = [
        {"label": literal, "value": literal}
        for literal in ("true", "false")
        if literal not in present
    ] + options
    if isinstance(entry.get("default_value"), bool):
        entry["default_value"] = _boolean_default_as_option(
            entry["default_value"], entry["options"]
        )


def _apply_typed_defaults(
    entries: list[dict],
    typed_defaults: dict[tuple[str, ...], Any],
) -> None:
    """Mark a typed_schema discriminator optional and pin its ``default_value``.

    Only applies when the default is one of the discriminator's own
    options — a component-level default can otherwise bleed onto a
    platform entry with a different discriminator (``esp32_hosted``'s
    ``sdio`` onto ``update.esp32_hosted``'s ``embedded``/``http``).
    """
    if not typed_defaults:
        return

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        default = typed_defaults.get(path)
        if default is None:
            return
        options = entry.get("options") or []
        if not any(str(o.get("value")) == str(default) for o in options):
            return
        entry["default_value"] = default
        entry["required"] = False

    _walk_catalog_entries(entries, visit)


def _apply_unit_of_measurement_options(entries: list[dict]) -> None:
    """Fill ``unit_of_measurement`` options from ``esphome.const.UNIT_*``.

    The schema marks the field with ``data_type:
    validate_unit_of_measurement`` and a custom validator function —
    no enum values, even though ESPHome ships a curated set of common
    units (``W``, ``V``, ``A``, ``°C``, ``%``, ...). Pull them from
    ``esphome.const`` and surface as suggestions with
    ``allow_custom_value=True`` so the frontend renders an
    autocomplete combobox: pick a common unit or type a custom one.

    Walks recursively so entity sub-readings (``sensor.dht.humidity``)
    also get the suggestions.
    """
    options = _UNIT_OF_MEASUREMENT_OPTIONS
    if not options:
        return

    def walk(items: list[dict]) -> None:
        for entry in items:
            if (
                entry.get("key") == "unit_of_measurement"
                and entry.get("type") == "string"
                and not entry.get("options")
            ):
                entry["options"] = options
                entry["allow_custom_value"] = True
            inner = entry.get("config_entries")
            if inner:
                walk(inner)

    walk(entries)


@cache
def _load_board_index() -> list[dict]:
    """
    Load the committed ``boards.index.json`` (each board carries esphome.platform/board).

    Read from disk, so the catalog-sync workflow re-stamps boards before
    this sync; ``allow_custom_value`` covers any board id not listed.
    """
    data = orjson.loads((_DEFINITIONS_DIR / "boards.index.json").read_bytes())
    boards = data.get("boards") if isinstance(data, dict) else data
    return boards or []


def _board_options_for_platform(platform: str) -> list[dict]:
    """Distinct ``esphome.board`` ids for *platform* as sorted ``{label, value}`` dicts."""
    ids: set[str] = set()
    for entry in _load_board_index():
        esphome = entry.get("esphome") or {}
        if esphome.get("platform") != platform:
            continue
        board = esphome.get("board")
        if board:
            ids.add(board)
    return [{"label": board, "value": board} for board in sorted(ids)]


def _apply_board_options(component_id: str, entries: list[dict]) -> None:
    """
    Surface a variant-less platform's ``board`` as a board-catalog combobox.

    Attaches the platform's catalog board ids as ``options`` plus
    ``allow_custom_value`` so the frontend renders a pick-or-type combobox;
    free-text preserves board's ``cv.string_strict`` openness.
    """
    if component_id not in _BOARD_COMBOBOX_PLATFORMS:
        return
    options = _board_options_for_platform(component_id)
    if not options:
        return
    for entry in entries:
        if entry.get("key") == "board":
            entry["options"] = options
            entry["allow_custom_value"] = True
            break


def _logger_uart_platform_options() -> dict[str, list[dict[str, str]]]:
    """Per-variant logger ``hardware_uart`` choices from the live logger module.

    A custom ``uart_selection`` validator gates the set, so the schema bundle
    can't carry it; introspected from ``UART_SELECTION_*`` and keyed via the
    shared ``variant_to_key`` so lookups hit. Failures propagate to fail the
    sync loudly.
    """
    from esphome.components import logger as _logger

    out: dict[str, list[dict[str, str]]] = {}

    def add(raw_key: str, values: list[str]) -> None:
        out[variant_to_key(raw_key)] = [{"label": v, "value": v} for v in values]

    for variant, values in _logger.UART_SELECTION_ESP32.items():
        add(variant, values)
    for component, values in _logger.UART_SELECTION_LIBRETINY.items():
        add(component, values)
    add("esp8266", _logger.UART_SELECTION_ESP8266)
    add(RP2_CANONICAL_PLATFORM, _logger.UART_SELECTION_RP2040)
    add("nrf52", _logger.UART_SELECTION_NRF52)
    # A per-chip default row (``nrf52_54l15``) needs its own choices, matching upstream's uart_selection
    from esphome import loader
    from esphome.components.nrf52 import const as nrf52_const

    without_usb = getattr(nrf52_const, "VARIANTS_WITHOUT_USB", frozenset())
    defaults = _collect_platform_defaults(loader.get_component("logger")).get(
        ("hardware_uart",), {}
    )
    for key in defaults:
        if key.startswith("nrf52_"):
            variant = _logger_default_key(key).upper()
            add(key, [_logger.UART0] if variant in without_usb else _logger.UART_SELECTION_NRF52)
    return out


_LOGGER_UART_PLATFORM_OPTIONS: dict[str, list[dict[str, str]]] = _logger_uart_platform_options()


def _apply_logger_uart_options(component_id: str, entries: list[dict]) -> None:
    """Make logger ``hardware_uart`` a per-platform UART combobox.

    Attaches the per-variant choices as ``platform_options`` (resolved to
    ``options`` per target by the component controller) plus
    ``allow_custom_value`` so the frontend renders a pick-or-type combobox.
    """
    if component_id != "logger" or not _LOGGER_UART_PLATFORM_OPTIONS:
        return
    for entry in entries:
        if entry.get("key") == "hardware_uart":
            entry["platform_options"] = _LOGGER_UART_PLATFORM_OPTIONS
            entry["allow_custom_value"] = True
            break


def _ethernet_type_platform_options() -> dict[str, list[dict[str, str]]]:
    """
    Ethernet's per-platform ``type`` choices from the live schema's gates.

    The schema bundle ships a flat union. The ESP32 SPI chips also pass
    RP2's gate, but ``_validate`` limits RP2 to ``RP2_ETHERNET_TYPES``.
    """
    from esphome.components import ethernet as _ethernet

    gates = {
        t: _platform_set(branch)
        for t, branch in _typed_branch_schemas(_ethernet.CONFIG_SCHEMA).items()
    }
    esp32 = {t for t, gate in gates.items() if gate is None or "esp32" in gate}
    spi = set(_ethernet.SPI_ETHERNET_TYPES)
    rp2 = set(_ethernet.RP2_ETHERNET_TYPES) | {
        t for t, gate in gates.items() if gate and RP2_CANONICAL_PLATFORM in gate and t not in spi
    }
    return {
        "esp32": [{"label": t, "value": t} for t in sorted(esp32)],
        RP2_CANONICAL_PLATFORM: [{"label": t, "value": t} for t in sorted(rp2)],
    }


def _apply_ethernet_platform_split(component: dict) -> None:
    """
    Stamp ethernet's ``type`` ``platform_options`` from the live split.

    The component's ``supported_platforms`` becomes the option-map keys;
    ``type`` is required, so no valid type means no platform support.
    """
    if component["id"] != "ethernet":
        return
    options = _ethernet_type_platform_options()
    if not options:
        return
    for entry in component["config_entries"]:
        if entry["key"] == "type":
            entry["platform_options"] = options
            break
    component["supported_platforms"] = sorted(options)


@contextlib.contextmanager
def _esp32_variant_context(variant: str) -> Iterator[None]:
    """Set ``CORE.data`` so esphome resolves as if compiling for *variant*.

    Lets a variant-gated callable (psram's ``get_config_schema``) run; the
    prior ``CORE.data`` state is restored on exit so the build can't leak
    between variants.
    """
    from esphome.components.esp32 import KEY_ESP32, KEY_VARIANT
    from esphome.const import KEY_CORE, KEY_TARGET_PLATFORM, PLATFORM_ESP32
    from esphome.core import CORE

    saved = {k: CORE.data.get(k) for k in (KEY_CORE, KEY_ESP32)}
    CORE.data[KEY_CORE] = {KEY_TARGET_PLATFORM: PLATFORM_ESP32}
    CORE.data[KEY_ESP32] = {KEY_VARIANT: variant}
    try:
        yield
    finally:
        for key, prev in saved.items():
            if prev is None:
                CORE.data.pop(key, None)
            else:
                CORE.data[key] = prev


def _psram_config_entries() -> list[dict]:
    """
    Synthesize psram's structured editor from its ``CONFIG_SCHEMA``.

    A variant enum exposes its ``{value: [variants]}`` map via
    ``SCHEMA_EXTRACT``.
    """
    from esphome.components import psram as _psram

    fields = _psram_static_fields(_psram.CONFIG_SCHEMA)
    return _sort_entries([_psram_entry(name, field) for name, field in fields.items()])


def _psram_static_fields(config_schema: Any) -> dict[str, dict[str, Any]]:
    """Per-field map from psram's static ``CONFIG_SCHEMA``."""
    fields: dict[str, dict[str, Any]] = {}

    def visit(key: Any, name: str, validator: Any, path: tuple[str, ...]) -> None:
        if len(path) != 1 or name == "id":
            return
        field = _psram_field(fields, key, name)
        if getattr(validator, "__name__", "") == "boolean":
            field["bool"] = True
            return
        for value, variants in _variant_enum_map(validator).items():
            field["options"][value] = [v.lower() for v in variants]

    _walk_schema_keys(config_schema, visit)
    return fields


def _variant_enum_map(validator: Any) -> dict[str, list[str]]:
    """Return the ``{value: [variants]}`` map a variant enum yields, or empty."""
    import esphome.config_validation as cv

    try:
        result = validator(cv.SCHEMA_EXTRACT)
    except vol.Invalid:
        return {}  # a non-variant validator (e.g. cv.boolean) rejects the sentinel
    # Any other error is a real bug in a variant enum — let it surface, not vanish.
    if isinstance(result, dict) and all(isinstance(v, list) for v in result.values()):
        return result
    return {}


def _psram_field(fields: dict[str, dict[str, Any]], key: Any, name: str) -> dict[str, Any]:
    """Get or create the per-key accumulator (default, is-bool, options)."""
    return fields.setdefault(name, {"default": _marker_default(key), "bool": False, "options": {}})


def _marker_default(key: Any, *, undefined: Any = None) -> Any:
    """Resolve a voluptuous marker's default value, *undefined* when it has none."""
    default = getattr(key, "default", vol.UNDEFINED)
    if default is None or default is vol.UNDEFINED:
        return undefined
    value = default() if callable(default) else default
    return undefined if value is vol.UNDEFINED else value


def _psram_entry(name: str, field: dict[str, Any]) -> dict:
    is_bool = field["bool"]
    entry: dict[str, Any] = {
        "key": name,
        "type": "boolean" if is_bool else "string",
        "label": _key_to_label(name),
        # The boolean flags (enable_ecc, disabled, ignore_not_found) are niche;
        # the mode / speed selects are the primary config.
        "advanced": is_bool,
    }
    if is_bool:
        # Boolean defaults are the same on every chip, so they're safe to ship.
        entry["default_value"] = field["default"]
    options = field["options"]
    if options:
        # Options union every variant, so no single default_value is valid on all
        # chips (ESP32-P4 wants hex / 20MHZ, not quad / 40MHZ); ship none and let
        # ESPHome apply the per-chip default. Each option carries its variants so
        # the editor can filter to the selected one. Order ascending by value.
        entry["options"] = [
            {"label": str(v), "value": str(v), "variants": sorted(set(options[v]))}
            for v in _ordered_options(list(options))
        ]
    return entry


def _ordered_options(options: list[str | int]) -> list[str | int]:
    """Sort by leading integer when every value has one, else keep first-seen order."""
    keys = [re.match(r"\d+", str(v)) for v in options]
    if all(keys):
        return [
            v for _, v in sorted(zip(keys, options, strict=True), key=lambda kv: int(kv[0].group()))
        ]
    return options


def _apply_psram_options(component_id: str, entries: list[dict]) -> None:
    """Synthesize psram's editor when the bundle schema is empty (older esphome)."""
    if component_id != "psram" or entries:
        return
    entries.extend(_psram_config_entries())


def _apply_esp32_options(component_id: str, entries: list[dict]) -> None:
    """Default esp32's framework ``type`` and surface curated advanced fields."""
    if component_id != "esp32":
        return
    framework = next((e for e in entries if e.get("key") == "framework"), None)
    if not framework:
        return
    _surface_esp32_advanced_fields(framework)
    default = _esp32_default_framework()
    if default is None:
        return
    type_entry = next(
        (e for e in framework.get("config_entries", []) if e.get("key") == "type"), None
    )
    if type_entry is None or type_entry.get("default_value") is not None:
        return  # fill in a missing default; never clobber one the bundle carries
    if default in {o["value"] for o in type_entry.get("options", [])}:
        type_entry["default_value"] = default


def _surface_esp32_advanced_fields(framework: dict) -> None:
    """
    Surface ``_ESP32_ADVANCED_VISIBLE`` fields under ``framework.advanced``.

    Upstream marks the whole ``advanced`` group ``yaml_only``, so the cascade
    hides every child. Runs post-cascade: show the curated fields and their
    ``advanced`` group on the framework form (the group *is* the disclosure —
    don't bury it behind the form's generic "Show advanced settings" too);
    siblings keep ``hidden=True``.
    """
    advanced = next(
        (e for e in framework.get("config_entries", []) if e.get("key") == "advanced"), None
    )
    if not advanced:
        return
    # Direct children of the group only — every curated key is a leaf of
    # ``advanced``; a deeper nesting would no-op here (the catalog test catches it).
    promoted = [
        child
        for child in advanced.get("config_entries", [])
        if child.get("key") in _ESP32_ADVANCED_VISIBLE
    ]
    if not promoted:
        return
    advanced["hidden"] = False
    advanced["advanced"] = False  # render the "Advanced" group card on the framework form
    for child in promoted:
        child["hidden"] = False
        child["advanced"] = False  # render inside the group, not behind its own disclosure
        gate = _esp32_variant_gate(child["key"], _ESP32_ADVANCED_VISIBLE[child["key"]])
        if gate:
            # Gate on the sibling ``variant`` at the esp32-component root; the
            # frontend resolves a nested ``depends_on`` against the component root.
            child["depends_on"] = "variant"
            child["depends_on_value_any"] = list(gate)


@cache
def _esp32_default_framework() -> str | None:
    """Validate a minimal config so esp32's schema fills in the framework type."""
    from esphome.components import esp32
    from esphome.const import CONF_FRAMEWORK, CONF_TYPE, CONF_VARIANT

    # A non-Arduino variant keeps the validate-time migration notice quiet.
    variant = next((v for v in esp32.VARIANTS if v not in esp32.ARDUINO_ALLOWED_VARIANTS), None)
    if variant is None:
        return None
    with _esp32_variant_context(variant):
        config = esp32.CONFIG_SCHEMA({CONF_VARIANT: variant})
    return config[CONF_FRAMEWORK][CONF_TYPE]


@cache
def _esp32_variant_gate(field_key: str, probe_value: bool | str = True) -> tuple[str, ...] | None:
    """
    Variants a ``framework.advanced`` field is valid on — ``None`` for all.

    esphome gates some advanced knobs to specific chips in its FINAL_VALIDATE
    (``sram1_as_iram`` → classic ESP32 only). Derive that by setting the field
    to *probe_value* per variant and keeping the ones esphome doesn't reject,
    so an upstream change flows through without a hand-maintained list. Returns
    esphome's canonical value plus the lowercase form boards write; ``None``
    only when every testable variant accepts it (no gate needed).
    """
    import esphome.config_validation as cv
    import esphome.final_validate as fv
    from esphome.components import esp32
    from esphome.const import (
        CONF_ADVANCED,
        CONF_ESPHOME,
        CONF_FRAMEWORK,
        CONF_TYPE,
        CONF_VARIANT,
    )

    accepted: list[str] = []
    tested = 0
    for variant in esp32.VARIANTS:
        raw = {
            CONF_VARIANT: variant,
            CONF_FRAMEWORK: {CONF_TYPE: "esp-idf", CONF_ADVANCED: {field_key: probe_value}},
        }
        with _esp32_variant_context(variant):
            try:
                config = esp32.CONFIG_SCHEMA(raw)
            except cv.Invalid:
                continue  # variant needs more than a bare config; not testable here
            tested += 1
            token = fv.full_config.set({CONF_ESPHOME: {}})
            try:
                esp32.final_validate(config)
                accepted.append(variant)
            except cv.Invalid as err:
                # Rejected specifically for this field (its key in the error's
                # path or message) → gated off this variant; any other error
                # means the field itself is fine here. Checking both path and
                # message keeps this robust if esphome moves where it reports.
                errors = getattr(err, "errors", [err])
                if not any(field_key in (e.path or []) or field_key in str(e) for e in errors):
                    accepted.append(variant)
            finally:
                fv.full_config.reset(token)
    # Fail loud on the degenerate cases rather than silently ungating: a curated
    # advanced field must be valid on at least one variant, and if no variant's
    # base config validated the derivation itself is broken (upstream schema shift).
    if tested == 0:
        raise RuntimeError(
            f"esp32 variant gate for {field_key!r}: no variant validated a base config"
        )
    if not accepted:
        raise RuntimeError(f"esp32 variant gate: {field_key!r} is rejected on every variant")
    if len(accepted) == tested:
        return None  # valid on every variant → no gate
    return tuple(_case_widened_gate_values(accepted))


def _promote_multi_value_keys(entries: list[dict]) -> None:
    """
    Promote ``id`` / ``*_id`` children off Advanced for list rows.

    Acts on ``id`` and ``*_id`` children of ``multi_value=True``
    NESTED parents (``esphome.devices``, ``esphome.areas``, …):
    demotes them off the Advanced toggle, and promotes the
    parent's own ``id`` to *required*. ``_id`` references
    (``area_id``) stay optional — a device with no area is a
    valid config; a device with no id is not.

    The upstream schema marks own-id fields advanced because
    ESPHome's id system auto-generates one for top-level
    components like ``sensor.dht``. For repeatable nested
    mappings the id IS the cross-reference primary key — without
    it nothing else can point at the row — so the visual editor
    needs it on the main form, not behind the Advanced toggle.
    Without this fix a fresh row from the renderer's Add button
    looks like it accepts only ``name`` (issue #434).
    """

    def visit(entry: dict, _path: tuple[str, ...]) -> None:
        if not entry.get("multi_value") or entry.get("type") != "nested":
            return
        inner = entry.get("config_entries") or []
        mutated = False
        for child in inner:
            is_own_id = child["key"] == "id" and child.get("type") == "id"
            if not (is_own_id or child["key"].endswith("_id")):
                continue
            # Flip the ``mutated`` flag only when a flag actually
            # changes — if a future upstream-schema release already
            # marks ``id`` non-advanced + required we'd otherwise
            # re-sort a list that's already correct, potentially
            # disturbing an order the schema authors picked
            # deliberately.
            if child.get("advanced"):
                child["advanced"] = False
                mutated = True
            if is_own_id and not child.get("required"):
                child["required"] = True
                mutated = True
        # Demoting from advanced changes ``_sort_entries``' sort key
        # (non-advanced first, then by ``_IMPORTANT_KEY_ORDER``), so
        # an advanced sibling like ``comment`` would otherwise stay
        # ahead of the now-non-advanced ``id``. Re-sort to keep the
        # form's ordering invariant.
        if mutated:
            entry["config_entries"] = _sort_entries(inner)

    _walk_catalog_entries(entries, visit)


def _load_unit_of_measurement_options() -> list[dict[str, str]]:
    """Best-effort: read ``esphome.const`` for ``UNIT_*`` constants.

    Returns a list of ``{label, value}`` dicts sorted alphabetically.
    Empty list when esphome isn't importable.
    """
    try:
        from esphome import const
    except Exception:
        return []
    raw = sorted(
        {
            getattr(const, name)
            for name in dir(const)
            if name.startswith("UNIT_") and isinstance(getattr(const, name), str)
        }
    )
    # UNIT_EMPTY ("") would render as a blank row; the cleared combobox
    # already means "no unit".
    return [{"label": v, "value": v} for v in raw if v]


_UNIT_OF_MEASUREMENT_OPTIONS: list[dict[str, str]] = _load_unit_of_measurement_options()


def _apply_platform_defaults(
    entries: list[dict],
    platform_defaults: dict[tuple[str, ...], dict[str, Any]],
) -> None:
    """Layer ``platform_defaults`` from introspection onto matching entries."""
    if not platform_defaults:
        return

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        pd = platform_defaults.get(path)
        if pd:
            entry["platform_defaults"] = pd

    _walk_catalog_entries(entries, visit)


def _leaf_platform_set(node: Any) -> frozenset[str] | None:
    """
    Platform constraint of a single validator closure, else None.

    ``cv.only_on`` carries its list in the ``platforms`` nonlocal;
    requiring a target-platform component (``cv.requires_component``
    with a chip name) equals restricting the field to that platform.
    """
    if not (callable(node) and getattr(node, "__closure__", None)):
        return None
    try:
        nonlocals = _closure_nonlocals(node)
    except (TypeError, ValueError):
        nonlocals = {}
    platforms = nonlocals.get("platforms")
    if isinstance(platforms, list):
        # ``Platform`` is a ``StrEnum``; ``str()`` yields the
        # canonical identifier (``esp32``, ``esp8266``, ...).
        names = [str(p) for p in platforms if isinstance(p, str | StrEnum)]
        if names:
            return frozenset(names)
    comp = _requires_component_name(node)
    if comp is not None and comp in _target_platform_names():
        return frozenset({comp})
    return None


def _platform_set(node: Any) -> frozenset[str] | None:
    """
    Return allowed target platforms for *node*, or ``None`` if unconstrained.

    Walks ``cv.only_on`` / ``cv.only_on_<platform>`` validator
    closures plus the ``vol.All`` / ``vol.Any`` combinators they
    appear inside:

    - closure: ``cv.only_on(platforms)`` returns a closure that
      captures ``platforms`` as a nonlocal. ``inspect.getclosurevars``
      reads it back by name — no qualname / cell-index coupling, so
      we keep working if upstream renames the inner function.
      ``platforms`` is unique to ``only_on`` in
      ``esphome.config_validation`` (the framework variant uses
      ``frameworks``), so a name-only check is unambiguous.
    - ``vol.Any``: union of branch constraints. If any branch is
      unconstrained the whole Any accepts every platform → ``None``.
    - ``vol.All``: intersection of branch constraints, ignoring
      unconstrained children.

    Returns ``None`` (not an empty set) when nothing along the
    chain constrains platform — empty-set would mean "no platform
    accepted," a schema bug we don't want to silently mask.
    """
    if (leaf := _leaf_platform_set(node)) is not None:
        return leaf

    if isinstance(node, vol.Any):
        sets = [_platform_set(child) for child in node.validators]
        if not sets or any(s is None for s in sets):
            # Empty Any (no branches) accepts nothing, but that's a
            # schema bug we don't model here; an unconstrained branch
            # makes the whole Any unconstrained.
            return None
        return frozenset().union(*sets)

    if isinstance(node, vol.All):
        constrained = [
            s for s in (_platform_set(child) for child in node.validators) if s is not None
        ]
        if not constrained:
            return None
        return _intersect_platform_sets(constrained, "disjoint cv.only_on gates in vol.All chain")

    return None


def _intersect_platform_sets(sets: Sequence[frozenset[str]], context: str) -> frozenset[str] | None:
    """
    Intersect conjunctive platform constraints; an empty result warns and yields None.

    The wire format can't express "no platforms" (``[]`` means
    unrestricted), so a disjoint intersection — an upstream schema bug —
    logs and leaves the field unconstrained for the compile-time
    validator to catch.
    """
    result = frozenset.intersection(*sets)
    if not result:
        _LOGGER.warning(
            "platform constraint intersection collapsed to empty (%s): %r",
            context,
            [sorted(s) for s in sets],
        )
    return result or None


def _collect_platform_constraints(
    manifest: Any,
) -> dict[tuple[str, ...], list[str]]:
    """
    Walk the live ``CONFIG_SCHEMA`` for per-field platform gates.

    Recovers value-side ``cv.only_on`` validators and chip-keyed
    ``cv.OnlyWith`` key markers.

    Returns ``{key_path: sorted_platforms}`` keyed by tuple paths
    so nested fields can be looked up unambiguously. A path that
    isn't in the returned dict has no platform constraint
    (the common case — fields like ``free``/``loop_time`` on
    ``sensor.debug`` are valid on every platform the parent
    component runs on).

    Empty dict when the component has no schema.
    """
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}

    out: dict[tuple[str, ...], list[str]] = {}

    def visit(key: Any, _key_name: str, val: Any, path: tuple[str, ...]) -> None:
        value_set = _platform_set(val)
        key_set = _only_with_platforms(key)
        if value_set and key_set:
            # A chip-keyed ``cv.OnlyWith`` and a value-side ``cv.only_on``
            # on the same field are conjunctive.
            constraint = _intersect_platform_sets(
                (value_set, key_set), f"cv.OnlyWith chips vs value gate at {path!r}"
            )
        else:
            constraint = value_set or key_set
        if constraint:
            out[path] = sorted(constraint)

    _walk_schema_keys(schema, visit)
    return out


def _apply_platform_constraints(
    entries: list[dict],
    constraints: dict[tuple[str, ...], list[str]],
) -> None:
    """Stamp ``supported_platforms`` onto entries whose path is gated."""
    if not constraints:
        return

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        constraint = constraints.get(path)
        if constraint:
            entry["supported_platforms"] = _expand_libretiny(constraint)

    _walk_catalog_entries(entries, visit)


# ``cv.has_*_one_key`` closures share the qualname template
# ``has_<kind>_key.<locals>.validate``. We pin against that template
# rather than the ``__name__`` (uniformly ``"validate"``) so a
# legitimate validator from another factory can't masquerade as a
# cardinality constraint. Mirrors the
# :data:`RequiredGroupKind` wire values one-for-one — if upstream
# adds a fifth cardinality validator the mapping needs a new entry
# and the model enum a new member, in lockstep.
_HAS_KEY_QUALNAMES: dict[str, str] = {
    "has_exactly_one_key.<locals>.validate": "exactly_one",
    "has_at_least_one_key.<locals>.validate": "at_least_one",
    "has_at_most_one_key.<locals>.validate": "at_most_one",
    "has_none_or_all_keys.<locals>.validate": "none_or_all",
}


def _required_group_from_validator(node: Any) -> dict[str, Any] | None:
    """Return a ``{kind, keys}`` spec when *node* is a ``cv.has_*_one_key`` closure."""
    qualname = getattr(node, "__qualname__", "") or ""
    kind = _HAS_KEY_QUALNAMES.get(qualname)
    if kind is None:
        return None
    try:
        nonlocals = _closure_nonlocals(node)
    except (TypeError, ValueError):
        return None
    keys = nonlocals.get("keys")
    if not isinstance(keys, tuple | list) or not keys:
        return None
    str_keys = [k for k in keys if isinstance(k, str)]
    if not str_keys:
        return None
    return {"kind": kind, "keys": str_keys}


def _groups_in_all_chain(node: Any) -> list[dict[str, Any]]:
    """
    Surface every ``cv.has_*_one_key`` validator in a ``vol.All`` chain.

    The iteration cap bounds a misbehaving cyclic chain.
    """
    out: list[dict[str, Any]] = []
    for _ in range(8):
        if not isinstance(node, vol.All):
            return out
        for child in node.validators:
            group = _required_group_from_validator(child)
            if group is not None:
                out.append(group)
        inner = next(
            (v for v in node.validators if isinstance(v, vol.All)),
            None,
        )
        if inner is None:
            return out
        node = inner
    return out


def _collect_inclusive_groups(
    manifest: Any,
) -> dict[tuple[str, ...], str]:
    """
    Walk the live ``CONFIG_SCHEMA`` for ``cv.Inclusive(...)`` markers.

    Returns ``{key_path: group_name}`` keyed by tuple paths. A
    field wrapped in ``cv.Inclusive(key, "foo")`` upstream surfaces
    as ``{("...", key): "foo"}`` — the frontend pairs this with
    the parent schema's ``required_groups`` to render the full
    "all members of group must be set, or none" rule.

    Empty dict when the component has no schema.
    """
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}

    out: dict[tuple[str, ...], str] = {}

    def visit(key: Any, _key_name: str, _val: Any, path: tuple[str, ...]) -> None:
        if not isinstance(key, vol.Inclusive):
            return
        # voluptuous historically named the attribute
        # ``group_of_exclusion`` (matching the sibling
        # ``Exclusive.group_of_exclusion``); esphome's vendored
        # voluptuous and modern upstream both renamed it to
        # ``group_of_inclusion``. Check both for resilience across
        # voluptuous releases.
        group = getattr(key, "group_of_inclusion", None) or getattr(key, "group_of_exclusion", None)
        if isinstance(group, str) and group:
            out[path] = group

    _walk_schema_keys(schema, visit)
    return out


def _collect_required_groups(
    manifest: Any,
) -> dict[tuple[str, ...], list[dict[str, Any]]]:
    """
    Walk the live ``CONFIG_SCHEMA`` for ``cv.has_*_one_key`` constraints.

    Returns ``{schema_path: [{kind, keys}, ...]}`` keyed by tuple
    paths. ``()`` is the component's top-level schema; non-empty
    paths target a nested schema (e.g.
    ``("networks", "eap")`` for ``wifi.networks[].eap``).

    Detection looks at the ``__qualname__`` of each callable
    validator inside the ``vol.All`` chain wrapping a schema.
    ``cv.has_exactly_one_key`` and friends are factory functions
    that return closures named ``"validate"`` — the qualname
    keeps the factory name (e.g.
    ``has_exactly_one_key.<locals>.validate``) so we can both
    detect them and recover their kind. The captured ``keys``
    nonlocal carries the field names the constraint applies to.

    Empty dict when the component has no schema.
    """
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}
    schema = _hidden_schema(schema) or schema

    out: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    visited: set[tuple[int, tuple[str, ...]]] = set()

    def walk(node: Any, path: tuple[str, ...], depth: int) -> None:
        if depth > 6:
            return
        if groups := _groups_in_all_chain(node):
            bucket = out.setdefault(path, [])
            bucket.extend(group for group in groups if group not in bucket)
        target = _unwrap_schema_to_dict(node)
        if target is None:
            # A constraint on a ``cv.typed_schema`` branch or a ``cv.ensure_list``
            # item schema lands at the field's own path, matching the catalog's
            # nesting.
            for branch in _same_path_branches(node):
                walk(branch, path, depth + 1)
            return
        marker = (id(target), path)
        if marker in visited:
            return
        visited.add(marker)
        for key, val in target.items():
            key_name = key.schema if hasattr(key, "schema") else str(key)
            walk(val, (*path, key_name), depth + 1)

    try:
        walk(schema, (), 0)
    except Exception:
        _LOGGER.debug("required-groups walk aborted on %r", schema, exc_info=True)
    return out


# Registries beyond esphome.automation's, imported one by one so a failure
# loses only that kind. Filter ids repeat across domains, hence one per domain.
_OPTIONAL_AUTOMATION_REGISTRIES: dict[str, tuple[str, str]] = {
    "light_effect": ("esphome.components.light.effects", "EFFECTS_REGISTRY"),
    "sensor.filter": ("esphome.components.sensor", "FILTER_REGISTRY"),
    "binary_sensor.filter": ("esphome.components.binary_sensor", "FILTER_REGISTRY"),
    "text_sensor.filter": ("esphome.components.text_sensor", "FILTER_REGISTRY"),
}

# Kinds a full sync must refine; text_sensor filters have nothing to refine.
_MUST_REFINE_KINDS = frozenset({"action", "condition", "light_effect", "sensor.filter"})

# Kinds that carry a ``required_groups`` field.
_REQUIRED_GROUP_KINDS = frozenset({"action", "condition"})


def _fail_on_unrefined_registries(registry_refined: dict[str, Any]) -> None:
    """Abort a full sync when a registry failed to import or a must-refine kind came back empty."""
    # SystemExit so a partially-imported esphome can't rewrite every
    # automation body de-refined and still exit 0.
    expected = {"action", "condition", *_OPTIONAL_AUTOMATION_REGISTRIES}
    if unavailable := expected - _automation_registries().keys():
        raise SystemExit(f"automation registries {sorted(unavailable)} failed to import.")
    if unrefined := _MUST_REFINE_KINDS - registry_refined.keys():
        raise SystemExit(
            f"automation registries {sorted(unrefined)} yielded no refinements after a "
            "full import sweep — the automations catalog would be de-refined."
        )


def _automation_registries() -> dict[str, Any]:
    """
    Return the live registry map keyed by automation kind.

    The registries fill during :func:`build_catalog`'s import sweep, so read
    them after it; ``--limit-component`` runs yield partial data. Empty when
    esphome isn't importable.
    """
    try:
        automation = importlib.import_module("esphome.automation")
    except Exception:
        _LOGGER.debug("automation registries unavailable", exc_info=True)
        return {}
    registries = {
        "action": automation.ACTION_REGISTRY,
        "condition": automation.CONDITION_REGISTRY,
    }
    for kind, (module_name, attr) in _OPTIONAL_AUTOMATION_REGISTRIES.items():
        try:
            registries[kind] = getattr(importlib.import_module(module_name), attr)
        except Exception:
            _LOGGER.warning("%s registry unavailable", kind, exc_info=True)
    return registries


def _iter_automation_registry_entries() -> Iterator[tuple[str, str, Any]]:
    """Yield ``(registry_type, registry_id, entry)`` across the live registries."""
    for registry_type, registry in _automation_registries().items():
        for registry_id, entry in registry.items():
            yield registry_type, registry_id, entry


def _collect_automation_registry_groups() -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Collect ``{registry_id: [{kind, keys}, ...]}`` per registry type from live esphome."""
    out: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for registry_type, registry_id, entry in _iter_automation_registry_entries():
        if groups := _groups_in_all_chain(getattr(entry, "raw_schema", None)):
            out.setdefault(registry_type, {})[registry_id] = groups
    return out


def _registry_entry_schema(entry: Any) -> Any | None:
    """
    Return a registry entry's walkable schema.

    A ``maybe_simple_value`` registration extracts to ``(validator, key)``;
    the validator half carries the fields.
    """
    schema = getattr(entry, "raw_schema", None)
    hidden = _hidden_schema(schema)
    if isinstance(hidden, tuple):
        if len(hidden) == 2 and callable(hidden[0]):
            return hidden[0]
        _LOGGER.warning("unrecognized registry extract shape %r; entry unrefined", hidden)
    return schema


def _collect_automation_refined_types() -> dict[str, dict[str, dict[tuple[str, ...], RefinedType]]]:
    """Collect ``{registry_id: {path: RefinedType}}`` per registry type from live esphome."""
    out: dict[str, dict[str, dict[tuple[str, ...], RefinedType]]] = {}
    for registry_type, registry_id, entry in _iter_automation_registry_entries():
        if refined := _refined_types_in_schema(_registry_entry_schema(entry)):
            out.setdefault(registry_type, {})[registry_id] = refined
    return out


def _collect_automation_field_ranges() -> dict[
    str, dict[str, dict[tuple[str, ...], tuple[int | float, int | float]]]
]:
    """Collect ``{registry_id: {path: (min, max)}}`` per registry type from live esphome."""
    out: dict[str, dict[str, dict[tuple[str, ...], tuple[int | float, int | float]]]] = {}
    for registry_type, registry_id, entry in _iter_automation_registry_entries():
        if ranges := _field_ranges_in_schema(_registry_entry_schema(entry)):
            out.setdefault(registry_type, {})[registry_id] = ranges
    return out


def _apply_inclusive_groups(
    entries: list[dict],
    groups: dict[tuple[str, ...], str],
) -> None:
    """Stamp ``group`` onto entries whose path is a ``cv.Inclusive`` marker."""
    if not groups:
        return

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        group = groups.get(path)
        if group:
            entry["group"] = group

    _walk_catalog_entries(entries, visit)


def _apply_required_groups(
    component: dict,
    groups: dict[tuple[str, ...], list[dict[str, Any]]],
) -> None:
    """
    Stamp ``required_groups`` onto the component root + nested entries.

    Constraints at path ``()`` live on the component itself; deeper
    paths attach to the matching nested ``ConfigEntry`` (only
    meaningful when the target entry is a ``NESTED`` container).
    Paths that don't match any catalog entry are silently dropped —
    schema-only constructs (``cv.ensure_list`` markers, internal
    wrappers) can show up in the schema walk without a catalog
    counterpart.

    Constraint-referenced sibling fields (plus every ``Inclusive``
    group member that shares the same group name) are promoted off
    ``advanced`` so the user can see the choices upstream actually
    requires — issue #924, where ``light.esp32_rmt_led_strip``'s
    required ``chipset`` field sat hidden under Advanced Settings.
    """
    if not groups:
        return
    root = groups.get(())
    if root:
        component["required_groups"] = [dict(g) for g in root]
        component["config_entries"] = _promote_constraint_members(
            component.get("config_entries") or [], root
        )

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        nested = groups.get(path)
        if not nested:
            return
        entry["required_groups"] = [dict(g) for g in nested]
        entry["config_entries"] = _promote_constraint_members(
            entry.get("config_entries") or [], nested
        )

    _walk_catalog_entries(component.get("config_entries") or [], visit)


def _promote_constraint_members(
    entries: list[dict],
    groups: list[dict[str, Any]],
) -> list[dict]:
    """
    Demote constraint-referenced siblings off ``advanced`` and re-sort.

    A field whose key appears in any ``required_group.keys`` — or
    that shares a ``group`` (``cv.Inclusive``) with such a field —
    must be visible on the main form, because the upstream schema
    fails validation without it. Returns the original list when
    nothing changed; otherwise a fresh, re-sorted list (the
    advanced/main split feeds into :func:`_sort_entries`'s key, so
    a demotion changes ordering).
    """
    keys_in_groups = {key for g in groups for key in g.get("keys", [])}
    if not keys_in_groups:
        return entries
    inclusive_groups = {
        e["group"] for e in entries if e["key"] in keys_in_groups and e.get("group")
    }
    mutated = False
    for entry in entries:
        if (
            entry["key"] in keys_in_groups
            or (inclusive_groups and entry.get("group") in inclusive_groups)
        ) and entry.get("advanced"):
            entry["advanced"] = False
            mutated = True
    if not mutated:
        return entries
    return _sort_entries(entries)


# Human-readable prefixes per ``cv.has_*_one_key`` kind. Kept short
# and ``**bold**`` so the markdown renderer makes the rule jump out
# above the schema-author's prose. The keys here mirror
# :data:`_HAS_KEY_QUALNAMES` values one-for-one.
_REQUIRED_GROUP_PREFIX: dict[str, str] = {
    "exactly_one": "**Required — set exactly one of:**",
    "at_least_one": "**Required — set at least one of:**",
    "at_most_one": "**Set at most one of:**",
    "none_or_all": "**Set together — all of these must be set, or all left blank:**",
}


def _annotate_constraint_descriptions(component: dict) -> None:
    """
    Prepend a markdown hint to descriptions of constraint-involved fields.

    The structured ``group`` / ``required_groups`` fields are the
    contract the frontend should eventually consume, but until that
    lands the rule has to reach the user through the description
    prose — otherwise issue #924 lingers (chipset is now visible,
    but the user has no idea they must pick it OR the manual-timing
    fields). The injected prefix is on its own paragraph above the
    original description so a future FE update that drops it can
    pattern-match the leading ``**Required`` / ``**Set`` lines.

    Recurses into nested ``NESTED`` entries' ``config_entries``,
    using each parent's ``required_groups`` for the in-scope hint.
    """

    def visit(entries: list[dict], groups: list[dict[str, Any]]) -> None:
        _annotate_scope(entries, groups)
        for entry in entries:
            inner = entry.get("config_entries")
            if inner:
                visit(inner, entry.get("required_groups") or [])

    visit(
        component.get("config_entries") or [],
        component.get("required_groups") or [],
    )


def _annotate_scope(entries: list[dict], required_groups: list[dict[str, Any]]) -> None:  # noqa: C901
    """Annotate one sibling list with its in-scope required + inclusive hints."""
    if not entries:
        return
    inclusive_members: dict[str, list[str]] = {}
    for entry in entries:
        group_name = entry.get("group")
        if group_name:
            inclusive_members.setdefault(group_name, []).append(entry["key"])

    for entry in entries:
        prefixes: list[str] = []
        for group in required_groups:
            if entry["key"] not in group.get("keys", []):
                continue
            others = [k for k in group["keys"] if k != entry["key"]]
            if not others:
                continue
            prefix = _REQUIRED_GROUP_PREFIX.get(group.get("kind", ""))
            if prefix is None:
                continue
            prefixes.append(f"{prefix} {_format_key_list(group['keys'])}.")
        group_name = entry.get("group")
        if group_name:
            siblings = [k for k in inclusive_members.get(group_name, []) if k != entry["key"]]
            if siblings:
                prefixes.append(
                    f"**Set together with:** {_format_key_list(siblings)} (all-or-none).",
                )
        if not prefixes:
            continue
        # Blank-line separator preserves paragraph breaks in
        # CommonMark — the prefix lands as a standalone paragraph
        # above the schema-author's prose.
        original = entry.get("description") or ""
        entry["description"] = "\n\n".join([*prefixes, original]).strip()


def _format_key_list(keys: list[str]) -> str:
    """Render keys as a comma-separated backticked list (markdown inline code)."""
    return ", ".join(f"`{k}`" for k in keys)


def _numeric_range_bounds(node: Any) -> tuple[int | float, int | float] | None:
    """
    Return ``(min, max)`` for a field's value validator, or ``None``.

    Walks ``vol.All`` chains collecting every ``vol.Range`` along the
    way and intersects them — ``cv.positive_int`` is itself
    ``cv.All(cv.int_, cv.Range(min=0))``, so a field declared as
    ``cv.All(cv.positive_int, cv.Range(min=1, max=15))`` must
    intersect both ranges to recover the tighter bound the user
    actually sees at compile time.

    Only emits when both bounds resolve to numeric (``int`` /
    ``float``) values:

    - ``vol.Range(min=1, max=15)`` → ``(1, 15)`` — surfaced.
    - ``vol.Range(min=0)`` (max unbounded) → ``None``, emit nothing
      so the data-type's natural bounds (or none) win.
    - ``vol.Range(max=TimePeriod(microseconds=4294967295))`` →
      ``None``, the wire format is numeric only.

    Disjoint chains where the intersection collapses to ``min > max``
    (e.g. ``cv.All(cv.Range(min=10), cv.Range(max=5))``) are an
    upstream schema bug — a field that accepts no value. The wire
    format ``[min, max]`` can't represent "accepts nothing," and a
    serialised ``[10, 5]`` would clamp wrong on the frontend. Log a
    warning so the upstream bug surfaces in the next sync run, then
    return ``None`` so the field stays unbounded — the compile-time
    validator catches the actual incompatibility.

    ``vol.Any`` branches aren't traversed: a field declared as
    ``vol.Any(vol.Range(min=1, max=10), vol.Range(min=20, max=30))``
    would mean "value is in [1, 10] OR [20, 30]," which the wire
    format's single ``[min, max]`` pair can't express. Skipping
    ``vol.Any`` entirely is the conservative choice — the field
    falls through to its ``data_type`` defaults (or no bounds), and
    the user still gets a compile-time validation error if they
    pick a number neither branch accepts. None of today's catalog
    components hit this shape; the limitation is documented for
    when a future schema introduces it.

    The schema bundle's ``data_type`` field surfaces this for fixed-
    width integers (``uint8_t`` → ``[0, 255]``) but not for
    ``positive_int`` chained with a ``cv.Range(...)``, which is the
    ``bluetooth_proxy.connection_slots`` case (issue #426 — the
    visual editor accepts any positive integer because the
    ``cv.Range(min=1, max=15)`` is dropped from the bundle).
    """
    mins: list[int | float] = []
    maxes: list[int | float] = []

    def collect(n: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(n, vol.Range):
            if isinstance(n.min, (int, float)) and not isinstance(n.min, bool):
                mins.append(n.min)
            if isinstance(n.max, (int, float)) and not isinstance(n.max, bool):
                maxes.append(n.max)
            return
        if isinstance(n, vol.All):
            for child in n.validators:
                collect(child, depth + 1)
            return
        # ``vol.Any`` deliberately not traversed — see docstring.
        inner = _templatable_inner(n)
        if inner is not None:
            collect(inner, depth + 1)

    collect(node)
    return _intersect_bounds(mins, maxes)


# JS ``Number.MAX_SAFE_INTEGER``: a bound beyond it is already imprecise
# after the frontend's JSON.parse, so the catalog omits it — the same
# policy the static path applies by leaving ``hex_uint64_t`` rangeless.
_JS_MAX_SAFE_INTEGER = 2**53 - 1


def _intersect_bounds(
    mins: list[int | float], maxes: list[int | float]
) -> tuple[int | float, int | float] | None:
    """Intersect collected bounds; None when unbounded, disjoint (warned), or JS-unsafe."""
    if not mins or not maxes:
        return None
    lo, hi = max(mins), min(maxes)
    if max(abs(lo), abs(hi)) > _JS_MAX_SAFE_INTEGER:
        return None
    if lo > hi:
        # Disjoint Range constraints in a vol.All chain — schema bug
        # upstream, the field accepts no value. Surface so future
        # syncs catch the upstream bug, then return None so we don't
        # serialise an invalid ``[lo, hi]`` pair.
        _LOGGER.warning(
            "numeric range collapsed to empty (disjoint cv.Range constraints "
            "in vol.All chain): mins=%r maxes=%r",
            mins,
            maxes,
        )
        return None
    return (lo, hi)


def _collect_field_ranges(
    manifest: Any,
) -> dict[tuple[str, ...], tuple[int | float, int | float]]:
    """Walk the live ``CONFIG_SCHEMA`` for per-field ``vol.Range`` bounds."""
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}
    return _field_ranges_in_schema(schema)


def _field_ranges_in_schema(
    schema: Any,
) -> dict[tuple[str, ...], tuple[int | float, int | float]]:
    """``{key_path: (min, max)}`` for fields whose chain is a fully-bounded numeric range."""
    out: dict[tuple[str, ...], tuple[int | float, int | float]] = {}

    def visit(_key: Any, _key_name: str, val: Any, path: tuple[str, ...]) -> None:
        bounds = _numeric_range_bounds(val)
        if bounds is not None:
            out[path] = bounds

    _walk_schema_keys(schema, visit)
    return out


def _drop_machine_derived_ranges(
    component_id: str,
    field_ranges: dict[tuple[str, ...], tuple[int | float, int | float]],
) -> dict[tuple[str, ...], tuple[int | float, int | float]]:
    """Strip bounds the sync runner's hardware chose (``_MACHINE_DERIVED_RANGE_FIELDS``)."""
    denylisted = {path for owner, path in _MACHINE_DERIVED_RANGE_FIELDS if owner == component_id}
    if not denylisted:
        return field_ranges
    for path in denylisted - field_ranges.keys():
        # Same staleness posture as the disjoint-range warning: surface
        # a curated entry upstream no longer justifies.
        _LOGGER.warning(
            "machine-derived range entry %s.%s no longer walks a bound; "
            "drop it from _MACHINE_DERIVED_RANGE_FIELDS",
            component_id,
            ".".join(path),
        )
    return {path: bounds for path, bounds in field_ranges.items() if path not in denylisted}


def _platform_field_keys(platform_manifests: list[Any]) -> set[tuple[str, ...]]:
    """Every config-var key path (list-item paths included) across *platform_manifests*' schemas."""
    keys: set[tuple[str, ...]] = set()
    for manifest in platform_manifests:
        schema = getattr(manifest, "config_schema", None)
        if schema is None:
            continue
        _walk_schema_keys(schema, lambda _k, _kn, _v, path: keys.add(path))
    return keys


# Entry types whose input renders the ``range`` bound. Non-numeric
# entries never get one: a rescaling validator's bounds live in a
# space the typed form doesn't share (cv.percentage's 0-1 vs "50%").
_RANGE_ENTRY_TYPES = frozenset({"integer", "float", "float_with_unit"})


def _apply_field_ranges(
    entries: list[dict],
    ranges: dict[tuple[str, ...], tuple[int | float, int | float]],
    component_id: str = "",
) -> None:
    """Overlay schema-derived ``range`` bounds onto matching numeric entries.

    Live-introspected bounds are more specific than the static
    ``data_type`` defaults (e.g. ``uint8_t``'s ``[0, 255]``), so
    they override an existing range when present. The frontend's
    numeric input uses the bound to clamp / validate.
    """
    if not ranges:
        return
    dropped: list[str] = []

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        bounds = ranges.get(path)
        if bounds is None:
            return
        if entry.get("type") in _RANGE_ENTRY_TYPES:
            entry["range"] = list(bounds)
        else:
            dropped.append(f"{'.'.join(path)} ({entry.get('type')})")

    _walk_catalog_entries(entries, visit)
    if dropped:
        # The dropped bound is often the only visible symptom of a
        # mistyped field (a hex or percentage validator landing string).
        _LOGGER.warning(
            "%s: range dropped from %d non-numeric entries: %s",
            component_id or "<unknown>",
            len(dropped),
            ", ".join(dropped),
        )


def _list_fields_in_schema(schema: Any) -> dict[tuple[str, ...], bool]:
    """``{key_path: True}`` for each bare-list field in a single voluptuous *schema*."""
    out: dict[tuple[str, ...], bool] = {}

    def visit(_key: Any, _key_name: str, val: Any, path: tuple[str, ...]) -> None:
        if _is_list_validator(val):
            out[path] = True

    _walk_schema_keys(schema, visit)
    return out


def _registry_from_schema(schema: Any) -> Any:
    """
    Return the ESPHome ``Registry`` a ``cv.validate_registry_entry`` schema closes over, or None.

    A registry-typed platform schema (``remote_base``'s per-protocol
    receiver schemas) is a closure the dict walker can't descend; the
    registry it validates against lives in one of its closure cells.
    """
    if not callable(schema):
        return None
    try:
        from esphome.util import Registry
    except Exception:
        return None
    for cell in getattr(schema, "__closure__", None) or ():
        try:
            contents = cell.cell_contents
        except ValueError:
            continue
        if isinstance(contents, Registry):
            return contents
    return None


def _collect_list_fields(manifest: Any) -> dict[tuple[str, ...], bool]:
    """Walk the live ``CONFIG_SCHEMA`` for bare-list fields the bundle missed.

    Returns ``{key_path: True}`` for fields whose validator is a
    voluptuous list (see :func:`_is_list_validator`). A registry-typed
    schema is descended through the registry it closes over, keying each
    entry's fields under the entry name to match the nested catalog
    entries. Empty dict when the component has no schema.
    """
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}
    out = _list_fields_in_schema(schema)
    registry = _registry_from_schema(schema)
    if registry is not None:
        for name, entry in registry.items():
            entry_schema = getattr(entry, "schema", None)
            if entry_schema is None:
                continue
            for path in _list_fields_in_schema(entry_schema):
                out[(name, *path)] = True
    return out


def _apply_list_fields(entries: list[dict], list_fields: dict[tuple[str, ...], bool]) -> None:
    """Mark schema-derived bare-list fields ``multi_value`` so the editor renders a list editor."""
    if not list_fields:
        return

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        if list_fields.get(path):
            entry["multi_value"] = True

    _walk_catalog_entries(entries, visit)


#: Node types the rename walk descends into beyond functions.
_RENAME_SCHEMA_TYPES = (dict, vol.Schema)

#: Per-schema memo for :func:`_collect_rename_keys`. Schemas are
#: unhashable, so keyed on identity; the stored schema ref keeps the
#: id from being reused. Entries sharing a stem re-introspect the same
#: manifest, so the walk would otherwise repeat thousands of times per
#: sync.
_RENAME_KEYS_MEMO: dict[int, tuple[Any, dict[tuple[str, str], SchemaHit]]] = {}

#: ``(component, old, new)`` rename pairs the dashboard handles with
#: bespoke code — anchors the generic migration machinery can't
#: express (the api block/item respell; registry-node renames that
#: need the id alias). Direct pairs on a component or platform schema
#: ship data-driven through the migration-rules artifact instead. The
#: sync fails when introspection finds a pair that is neither, so a
#: new upstream ``cv.rename_key`` can't ship silently unhandled.
_HANDLED_RENAME_KEYS = {
    ("api", "services", "actions"),
    ("api", "service", "action"),
    # api's HOMEASSISTANT_ACTION_ACTION_SCHEMA, reachable only through
    # the action registry (under both registered names) — same pair,
    # keyed on the registry id the sweep attributes it to.
    ("homeassistant.action", "service", "action"),
    ("homeassistant.service", "service", "action"),
}

_UNHANDLED_RENAME_KEYS: set[tuple[str, str, str]] = set()

#: Per-schema memo for :func:`_schema_has_channel_colors_fold`; the
#: stored schema ref keeps the id from being reused.
_CHANNEL_COLORS_MEMO: dict[int, tuple[Any, SchemaHit | None]] = {}

#: Components acknowledged as bespoke-handled fold carriers. Empty is
#: the steady state: a platform-schema fold ships data-driven.
_HANDLED_CHANNEL_COLORS: set[str] = set()

#: Components whose schema carries ``light.migrate_channel_colors``
#: somewhere the ``platform_channel_colors`` rule can't address.
_UNHANDLED_CHANNEL_COLORS: set[str] = set()

#: Component ALIASES acknowledged as bespoke-handled on the dashboard
#: side, keyed on the legacy name. Empty is the steady state: a
#: top-level alias ships data-driven as a ``component_key`` rule.
_HANDLED_ALIASES: set[str] = set()

#: ``(legacy, canonical)`` aliases the ``component_key`` rule can't
#: express (the alias sits on a platform component, whose legacy
#: spelling also appears as ``- platform:`` values).
_UNHANDLED_ALIASES: set[tuple[str, str]] = set()


class MigrationRuleRow(NamedTuple):
    """One rule bound for the migration-rules artifact; the per-kind extras default empty."""

    kind: str
    old: str
    new: str
    component: str = ""
    domain: str = ""
    platform: str = ""
    list_key: str = ""

    @property
    def artifact_order(self) -> tuple[str, ...]:
        """Sort key of the emitted artifact: kind, then placement, then the pair."""
        return (
            self.kind,
            self.component,
            self.domain,
            self.platform,
            self.list_key,
            self.old,
            self.new,
        )


#: Rows bound for the migration-rules artifact, each mapped to upstream's
#: ``removed_in`` version (``None`` when it declares none).
_MIGRATION_RULES: dict[MigrationRuleRow, str | None] = {}


#: A migration validator's placement under the schema root: ``()`` on the
#: root's own chain, ``(key,)`` under a mapping key, ``(key, "[]")`` on
#: the items of that key's list, ``None`` anywhere else or mixed.
RenamePath = tuple[str, ...] | None

#: Path segment of a step that adds no placement (a validator chain
#: entry or a ``typed_schema`` variant), and of an ``ensure_list`` item.
_TRANSPARENT_SEGMENT = ""
_LIST_ITEM_SEGMENT = "[]"
#: Declared-key marker for a placement that may accept any key.
_ANY_KEY = "<any key>"
#: Nesting depth the rename walk stops at; a schema reaching it fails
#: the sync through a sentinel pair, like an unreadable validator. Live
#: schemas walk at most 24 deep.
_RENAME_WALK_DEPTH = 32
_DEPTH_CAPPED = "<schema past the depth cap>"

#: The ``typed_schema`` variants and ``cv.Any`` alternatives a placement
#: was reached through, as ``"<node id>:<type or index>"`` tags; a
#: sibling's mapping shares the path but not the lineage.
Lineage = tuple[str, ...]


class SchemaHit(NamedTuple):
    """A discovered migration validator's placement and upstream removal version."""

    path: RenamePath
    removed_in: str | None = None

    @property
    def direct(self) -> bool:
        """Whether it sits on the schema's own validator chain."""
        return self.path == ()

    @property
    def list_key(self) -> str | None:
        """The depth-1 list whose items carry it, else ``None``."""
        return self.path[0] if self.path is not None and len(self.path) == 2 else None


#: Manifests the rename sweep actually walked; zero at check time means
#: introspection's best-effort early returns silenced the canary.
_RENAME_SWEEP_COUNT = [0]

_REPR_KEY_RE = re.compile(r"^<function (\w+) at 0x[0-9a-f]+>$")

# A key legitimately never contains an address, so unanchored is safe.
_REPR_ADDRESS_RE = re.compile(r" at 0x[0-9a-f]+")

#: Callable wildcard matchers acknowledged as deliberately dropped.
#: ``validate_parameter_name``: script.execute accepts arbitrary
#: user-defined parameter names as action keys; the editor's dynamic
#: parameter form is driven by the scripts snapshot, not the catalog.
_HANDLED_WILDCARD_KEYS = frozenset({"validate_parameter_name"})

#: ``(component_id, key)``; component_id is "" on automation and nested
#: paths — the repr itself names the validator, enough to locate it.
_UNHANDLED_REPR_KEYS: set[tuple[str, str]] = set()

#: Component ids whose ``CONFIG_SCHEMA`` closure looks model-driven but isn't
#: the mipi extractor ``_collect_model_variance`` introspects.
_UNHANDLED_MODEL_DRIVEN: set[str] = set()


def _note_unhandled_rename_keys(component_id: str, pairs: Iterable[tuple[str, str]]) -> None:
    """Record every discovered rename pair missing from the handled list."""
    for old, new in pairs:
        if (component_id, old, new) not in _HANDLED_RENAME_KEYS:
            _UNHANDLED_RENAME_KEYS.add((component_id, old, new))


def _classify_rename_pairs(
    component_id: str,
    pairs: Mapping[tuple[str, str], SchemaHit],
    *,
    domain: str | None = None,
    platform_domain: bool = False,
) -> None:
    """
    Route discovered pairs: expressible → migration-rules artifact, else canary.

    A *direct* pair (the validator sits on the schema's own mapping, no
    wrapper descent) is a plain child-key rename the generic migration
    engine applies; a pair on the items of a platform item's depth-1
    list (``SchemaHit.list_key``) is a list-item field rename; anything
    else needs bespoke handling. *platform_domain* marks a
    platform-domain block, whose ``- platform:`` items
    ``component_block_field`` can't address, so its pairs fall to the
    canary.
    """
    for (old, new), hit in pairs.items():
        if (component_id, old, new) in _HANDLED_RENAME_KEYS:
            continue
        row = None if platform_domain else _rename_rule_row(component_id, old, new, hit, domain)
        if row is None:
            _UNHANDLED_RENAME_KEYS.add((component_id, old, new))
        else:
            _MIGRATION_RULES[row] = hit.removed_in


def _rename_rule_row(
    component_id: str, old: str, new: str, hit: SchemaHit, domain: str | None
) -> MigrationRuleRow | None:
    """Return the artifact row expressing *hit*'s placement, or ``None`` when no rule kind can."""
    if old == new:
        return None
    if hit.direct:
        if domain is None:
            return MigrationRuleRow("component_block_field", old, new, component=component_id)
        return MigrationRuleRow(
            "platform_item_field", old, new, domain=domain, platform=component_id
        )
    if domain is not None and hit.list_key:
        return MigrationRuleRow(
            "platform_item_list_field",
            old,
            new,
            domain=domain,
            platform=component_id,
            list_key=hit.list_key,
        )
    return None


def _sweep_component_aliases() -> None:
    """
    Emit each esphome component ALIAS as a ``component_key`` migration rule.

    An alias the respell can't safely cover falls to the canary: the
    canonical registers platforms under a domain (the legacy name
    appears as ``- platform:`` values), is itself a platform domain, or
    is a target platform whose canonical spelling the dashboard's
    parser doesn't know yet.
    """
    loader = _get_esphome_loader()
    if loader is None or getattr(loader, "get_alias_metadata", None) is None:
        raise SystemExit(
            "esphome.loader lacks alias metadata; the component-ALIAS sweep can't guard this sync"
        )
    for legacy, meta in loader.get_alias_metadata().items():
        if legacy in _HANDLED_ALIASES:
            continue
        manifest = loader.get_component(meta.canonical)
        if (
            manifest is None
            or manifest.is_platform_component
            or _enumerate_platform_manifests_by_domain(loader, meta.canonical)
            or (_known_target_platform(legacy) and not _known_target_platform(meta.canonical))
        ):
            _UNHANDLED_ALIASES.add((legacy, meta.canonical))
            continue
        _MIGRATION_RULES[MigrationRuleRow("component_key", legacy, meta.canonical)] = (
            meta.removal_version
        )


def _known_target_platform(name: str) -> bool:
    """Report whether the dashboard's ``Platform`` enum resolves *name*."""
    try:
        Platform(name)
    except ValueError:
        return False
    return True


def _fail_on_unhandled_renames() -> None:
    """Abort the sync when upstream added a ``cv.rename_key`` we don't handle.

    Also aborts on an inexpressible component ALIAS, and when the sweep
    walked nothing at all — introspection's best-effort early returns
    must not silence the canary.
    """
    if _RENAME_SWEEP_COUNT[0] == 0:
        raise SystemExit(
            "the cv.rename_key sweep walked no schemas; introspection is "
            "broken and the rename canary can't guard this sync"
        )
    if _UNHANDLED_RENAME_KEYS:
        rows = "\n".join(
            f"  {component}: {old} -> {new}"
            for component, old, new in sorted(_UNHANDLED_RENAME_KEYS)
        )
        raise SystemExit(
            "esphome added cv.rename_key pairs the dashboard doesn't handle:\n"
            f"{rows}\n"
            "Add hard-coded read support, a canonical respell on write, and a "
            "migration helper for each, then extend _HANDLED_RENAME_KEYS."
        )
    if _UNHANDLED_ALIASES:
        rows = "\n".join(
            f"  {legacy} -> {canonical}" for legacy, canonical in sorted(_UNHANDLED_ALIASES)
        )
        raise SystemExit(
            "esphome added component ALIASES the component_key migration "
            "rule can't express:\n"
            f"{rows}\n"
            "Add bespoke handling for each, then acknowledge it in _HANDLED_ALIASES."
        )
    if _UNHANDLED_CHANNEL_COLORS:
        rows = "\n".join(f"  {component}" for component in sorted(_UNHANDLED_CHANNEL_COLORS))
        raise SystemExit(
            "esphome components carry light.migrate_channel_colors outside a "
            "platform schema, which the platform_channel_colors rule can't "
            "address:\n"
            f"{rows}\n"
            "Extend the migration engine's fold to that shape, then "
            "acknowledge each in _HANDLED_CHANNEL_COLORS."
        )


def _fail_on_missing_channel_colors_rules(catalog: list[dict[str, Any]]) -> None:
    """
    Abort when the channel-colors fold's rules would silently vanish.

    Fires per platform when the built *catalog* (any platform carrying
    both ``rgb_order`` and ``channel_colors``) expects a rule this sweep
    didn't emit, and when esphome ships the fold but detection emitted
    nothing.
    """
    emitted = {
        (row.domain, row.platform)
        for row in _MIGRATION_RULES
        if row.kind == "platform_channel_colors"
    }
    # An acknowledged bespoke fold emits no rule; its catalog keys must
    # not wedge the sync.
    expected = {
        (d, p)
        for d, p in _catalog_channel_colors_platforms(catalog)
        if p not in _HANDLED_CHANNEL_COLORS
    }
    missing = expected - emitted
    if missing:
        rows = "\n".join(f"  {domain}: {platform}" for domain, platform in sorted(missing))
        raise SystemExit(
            "platform_channel_colors rules expected from the built catalog "
            "were not emitted:\n"
            f"{rows}\n"
            "Fix the fold detection, acknowledge a bespoke-handled platform "
            "in _HANDLED_CHANNEL_COLORS, or remove the fold machinery if "
            "upstream retired the migration."
        )
    if not emitted and not _HANDLED_CHANNEL_COLORS and _installed_esphome_has_channel_colors_fold():
        raise SystemExit(
            "esphome carries light.migrate_channel_colors but introspection "
            "emitted no platform_channel_colors rules; the fold detection is "
            "broken."
        )


def _catalog_channel_colors_platforms(catalog: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """``(domain, platform)`` pairs whose catalog entries carry both fold keys."""
    out: set[tuple[str, str]] = set()
    for record in catalog:
        record_id = record.get("id", "")
        if "." not in record_id:
            continue
        keys = {entry.get("key") for entry in record.get("config_entries") or []}
        if {"rgb_order", "channel_colors"} <= keys:
            domain, _, platform = record_id.partition(".")
            out.add((domain, platform))
    return out


def _installed_esphome_has_channel_colors_fold() -> bool:
    """
    Report whether the installed esphome ships ``light.migrate_channel_colors``.

    An import failure propagates.
    """
    from esphome.components import light

    return hasattr(light, "migrate_channel_colors")


def _guard_migration_rules(catalog: list[dict[str, Any]], esphome_version: str) -> None:
    """Carry retired committed rules forward, then abort on any rule that went missing."""
    _carry_retired_migration_rules(esphome_version)
    _fail_on_missing_channel_colors_rules(catalog)


def _carry_retired_migration_rules(esphome_version: str) -> None:
    """
    Keep committed rules this sweep no longer discovers, or abort.

    A rule whose ``removed_in`` release line *esphome_version* has reached
    is carried into ``_MIGRATION_RULES``; any other vanished rule fails.
    """
    vanished: dict[MigrationRuleRow, str | None] = {}
    for row, (_since, removed_in) in _committed_migration_rule_windows().items():
        if row in _MIGRATION_RULES:
            continue
        if removed_in is not None and release_line_reached(esphome_version, removed_in):
            _MIGRATION_RULES[row] = removed_in
            continue
        vanished[row] = removed_in
    if vanished:
        rows = "\n".join(
            f"  {row.kind} {row.component or f'{row.domain}/{row.platform}'}: "
            f"{row.old} -> {row.new} (removed_in {removed_in or 'none'})"
            for row, removed_in in sorted(vanished.items(), key=lambda i: i[0].artifact_order)
        )
        raise SystemExit(
            f"committed migration rules vanished against esphome {esphome_version} "
            "before retirement:\n"
            f"{rows}\n"
            "Fix the rename discovery, or delete the row from "
            "migration_rules.index.json if upstream dropped the rename early."
        )


def _committed_migration_rule_windows() -> dict[MigrationRuleRow, tuple[str, str | None]]:
    """``(since, removed_in)`` of every committed rule row; ``SystemExit`` on a malformed row."""
    out: dict[MigrationRuleRow, tuple[str, str | None]] = {}
    for rule in _committed_migration_rules():
        fields = {name: rule.get(name, "") for name in MigrationRuleRow._fields}
        since = rule.get("since")
        removed_in = rule.get("removed_in")
        if (
            not isinstance(since, str)
            or not isinstance(removed_in, str | None)
            or not all(isinstance(v, str) for v in fields.values())
        ):
            raise SystemExit(f"migration_rules.index.json: malformed committed row {rule!r}")
        out[MigrationRuleRow(**fields)] = (since, removed_in)
    return out


def _committed_migration_rules() -> list[dict[str, Any]]:
    """Read the committed artifact's rule rows; ``SystemExit`` when unreadable or malformed."""
    return _committed_artifact_rows(_MIGRATION_RULES_INDEX_FILE, "rules")


def _committed_artifact_rows(path: Path, key: str) -> list[dict[str, Any]]:
    """Read the committed artifact's *key* rows; ``SystemExit`` when unreadable or malformed."""
    try:
        payload = orjson.loads(path.read_bytes())
    except (OSError, orjson.JSONDecodeError) as exc:
        raise SystemExit(f"{path.name} unreadable: {exc}") from exc
    rows = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise SystemExit(f"{path.name}: payload must be {{'{key}': [...]}}")
    for row in rows:
        if not isinstance(row, dict):
            raise SystemExit(f"{path.name}: non-mapping {key} row")
    return rows


def _fail_on_unhandled_repr_keys() -> None:
    """Abort when the bundle carries a callable-repr config-var key we don't handle."""
    if not _UNHANDLED_REPR_KEYS:
        return
    rows = "\n".join(
        f"  {component or '(automation schema)'}: {key}"
        for component, key in sorted(_UNHANDLED_REPR_KEYS)
    )
    raise SystemExit(
        "the schema bundle carries callable-repr config-var keys the "
        "dashboard doesn't handle:\n"
        f"{rows}\n"
        "Decide whether the wildcard maps to a real editor surface or is "
        "dropped, then extend _HANDLED_WILDCARD_KEYS."
    )


def _fail_on_unhandled_schema_shapes() -> None:
    """Abort on schema shapes the sync can't faithfully convert."""
    _fail_on_unhandled_repr_keys()
    _fail_on_unhandled_model_driven()


def _fail_on_unhandled_model_driven() -> None:
    """Abort when a model-driven CONFIG_SCHEMA isn't the mipi extractor the sync introspects."""
    if not _UNHANDLED_MODEL_DRIVEN:
        return
    rows = "\n".join(f"  {cid}" for cid in sorted(_UNHANDLED_MODEL_DRIVEN))
    raise SystemExit(
        "model-driven CONFIG_SCHEMA closures the sync can't introspect — "
        "per-model requiredness would ship flattened to the representative "
        "model's:\n"
        f"{rows}\n"
        "Extend _collect_model_variance for the new extractor shape."
    )


def _collect_rename_keys(manifest: Any) -> dict[tuple[str, str], SchemaHit]:
    """
    Walk the live ``CONFIG_SCHEMA`` for ``cv.rename_key`` aliases.

    Returns ``{(old_key, new_key): SchemaHit}`` for every rename validator
    reachable from the schema, including list-item and wrapper-closure
    schemas; *direct* means it sits on the schema's own mapping (only a
    ``cv.All`` / ``.extend`` validator chain between it and the root).
    Empty dict when the component has no schema. Memoised per schema —
    callers must not mutate the result.
    """
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return {}
    return _schema_rename_keys(schema)


def _sweep_registry_rename_keys() -> None:
    """
    Sweep the automation registries for ``cv.rename_key`` pairs.

    Registered action/condition/trigger/effect schemas are reachable
    only through the registries, never a component ``CONFIG_SCHEMA``,
    so the manifest walk alone would miss a rename living in one.
    """
    for _registry_type, registry_id, entry in _iter_automation_registry_entries():
        schema = _registry_entry_schema(entry)
        if schema is None:
            continue
        if pairs := _schema_rename_keys(schema):
            _note_unhandled_rename_keys(registry_id, pairs)


def _schema_rename_keys(schema: Any) -> dict[tuple[str, str], SchemaHit]:
    """Walk *schema* for rename validators; memoised, don't mutate the result."""
    memoised = _RENAME_KEYS_MEMO.get(id(schema))
    if memoised is not None:
        return memoised[1]
    found: dict[tuple[str, str], set[tuple[RenamePath, Lineage]]] = {}
    removed: dict[tuple[str, str], str | None] = {}
    declared: dict[tuple[RenamePath, Lineage], set[str]] = {}
    enumerated: set[tuple[RenamePath, Lineage]] = set()
    visited: set[tuple[int, RenamePath, Lineage]] = set()
    stack: list[tuple[Any, int, RenamePath, Lineage]] = [(schema, 0, (), ())]
    while stack:
        node, depth, path, lineage = stack.pop()
        if node is None:
            continue
        if depth > _RENAME_WALK_DEPTH:
            hit: tuple[str, str, str | None] | None = (_DEPTH_CAPPED, _DEPTH_CAPPED, None)
        else:
            hit = _rename_key_pair(node) or _unreadable_wrapper_pair(node)
        if hit is not None:
            old_key, new_key, removed_in = hit
            pair = (old_key, new_key)
            # Rename validators bypass the visited gate so a shared
            # closure lets every path vote; the placement still counts
            # as reached, so a bare rename alone leaves it open.
            found.setdefault(pair, set()).add((path, lineage))
            removed[pair] = _merge_removed_in(pair, removed.get(pair), removed_in)
            if path is not None:
                declared.setdefault((path, lineage), set())
            continue
        # Keyed on placement too, so a node reachable along two paths
        # votes on both instead of by pop order.
        if (id(node), path, lineage) in visited:
            continue
        visited.add((id(node), path, lineage))
        children = list(_rename_walk_children(node))
        if path is not None:
            _declare_keys(declared, enumerated, node, path, lineage, children)
        stack.extend(
            (child, depth + 1, child_path, child_lineage)
            for child, child_path, child_lineage in _child_placements(path, lineage, children)
        )
    _open_unenumerated(declared, enumerated)
    paths = _sole_placements(found, declared)
    out = {pair: SchemaHit(paths[pair], removed[pair]) for pair in found}
    _RENAME_SWEEP_COUNT[0] += 1
    _RENAME_KEYS_MEMO[id(schema)] = (schema, out)
    return out


def _open_unenumerated(
    declared: dict[tuple[RenamePath, Lineage], set[str]],
    enumerated: set[tuple[RenamePath, Lineage]],
) -> None:
    """Mark every placement the walk reached without enumerating its keys as accepting any."""
    for placement in declared.keys() - enumerated:
        declared[placement].add(_ANY_KEY)


def _child_placements(
    path: RenamePath, lineage: Lineage, children: list[tuple[Any, str | None, str | None]]
) -> Iterator[tuple[Any, RenamePath, Lineage]]:
    """Yield each child with its placement and lineage; the lineage is dropped with the placement."""
    for child, segment, variant in children:
        child_path = _extend_rename_path(path, segment)
        if child_path is None:
            yield child, None, ()
        elif variant:
            yield child, child_path, (*lineage, variant)
        else:
            yield child, child_path, lineage


def _declare_keys(
    declared: dict[tuple[RenamePath, Lineage], set[str]],
    enumerated: set[tuple[RenamePath, Lineage]],
    node: Any,
    path: RenamePath,
    lineage: Lineage,
    children: list[tuple[Any, str | None, str | None]],
) -> None:
    """Record the keys *node* declares at its placement, and whether it enumerated them there."""
    keys = declared.setdefault((path, lineage), set())
    keys.update(
        segment
        for _child, segment, _variant in children
        if segment and segment != _LIST_ITEM_SEGMENT
    )
    if (isinstance(node, vol.Schema) and node.extra != vol.PREVENT_EXTRA) or any(
        segment is None for _child, segment, _variant in children
    ):
        keys.add(_ANY_KEY)
    # A mapping enumerates its placement, and so does a node dispatching
    # to children placed elsewhere (a wrapper, variants, alternatives); a
    # chain step leaves that to the children sharing its placement.
    if (
        isinstance(node, dict)
        or isinstance(getattr(node, "schema", None), dict)
        or any(segment != _TRANSPARENT_SEGMENT or variant for _c, segment, variant in children)
    ):
        enumerated.add((path, lineage))


def _merge_removed_in(pair: tuple[str, str], prior: str | None, seen: str | None) -> str | None:
    """Reconcile two sightings' ``removed_in``; ``SystemExit`` when both declare and disagree."""
    if None not in (prior, seen) and prior != seen:
        raise SystemExit(
            f"rename_key {pair}: conflicting removed_in {prior!r} vs {seen!r} across paths"
        )
    return prior or seen


def _sole_placements(
    found: dict[tuple[str, str], set[tuple[RenamePath, Lineage]]],
    declared: dict[tuple[RenamePath, Lineage], set[str]],
) -> dict[tuple[str, str], RenamePath]:
    """
    Return each pair's one placement, or ``None`` when no rule may respell it.

    Two pairs renaming one legacy key to different targets anywhere in
    one rewrite scope (sibling ``typed_schema`` variants) both become
    ``None``, whatever either pair's own placement resolves to: no rule
    carries the discriminator, so the first would respell the other
    variant's config to the wrong field.
    """
    targets: dict[tuple[str, tuple[str, ...]], set[str]] = {}
    for (old_key, new_key), placements in found.items():
        for path, _lineage in placements:
            for scope in _rewrite_scope(path):
                targets.setdefault((old_key, scope), set()).add(new_key)
    paths = {
        pair: _sole_placement(pair[0], placements, declared) for pair, placements in found.items()
    }
    return {
        pair: None
        if any(len(targets[(pair[0], scope)]) > 1 for scope in _rewrite_scope(path))
        else path
        for pair, path in paths.items()
    }


def _sole_placement(
    old_key: str,
    placements: set[tuple[RenamePath, Lineage]],
    declared: dict[tuple[RenamePath, Lineage], set[str]],
) -> RenamePath:
    """
    Return the one placement a rename sits at, or ``None`` when no rule may respell it.

    Mixed placement is inexpressible (a rule would cover only one
    occurrence), and so is a placement where a sibling ``typed_schema``
    variant still declares *old_key* anywhere the engine rewrites (the
    list items or the list's singleton mapping form), or accepts any
    key at or above it (a rule would respell a valid config). A
    declaration beneath the rename's own lineage is covered by it.
    """
    paths = {path for path, _lineage in placements}
    if len(paths) != 1:
        return None
    (path,) = paths
    if path is None:
        return None
    lineages = {lineage for _path, lineage in placements}
    rewritten = _rewrite_scope(path)
    prefixes = {path[:depth] for depth in range(len(path) + 1)}
    for (declared_path, lineage), keys in declared.items():
        if any(lineage[: len(own)] == own for own in lineages):
            continue
        if (declared_path in rewritten and old_key in keys) or (
            declared_path in prefixes and _ANY_KEY in keys
        ):
            return None
    return path


def _rewrite_scope(path: RenamePath) -> set[tuple[str, ...]]:
    """Every placement the engine respells for a rule at *path*; empty when inexpressible."""
    if path is None:
        return set()
    return {path[:1], path} if len(path) == 2 else {path}


def _extend_rename_path(path: RenamePath, segment: str | None) -> RenamePath:
    """Return the placement one *segment* below *path*; ``None`` once it leaves the expressible shapes."""
    if path is None or segment is None:
        return None
    if segment == _TRANSPARENT_SEGMENT:
        return path
    if segment == _LIST_ITEM_SEGMENT:
        return (*path, segment) if len(path) == 1 else None
    return (segment,) if path == () else None


def _classify_channel_colors_folds(
    component_id: str,
    manifest: Any,
    platform_manifests_by_domain: list[tuple[str, Any]],
) -> None:
    """
    Route discovered ``migrate_channel_colors`` folds.

    A fold sitting directly on a platform schema emits a rule row;
    anywhere else — a component manifest, or reachable only through a
    nested sub-schema the depth-1 runtime fold can't rewrite — falls to
    the canary.
    """
    canary = _collect_channel_colors_fold(manifest) is not None
    for domain, platform_manifest in platform_manifests_by_domain:
        fold = _collect_channel_colors_fold(platform_manifest)
        if fold is None:
            continue
        if fold.direct:
            row = MigrationRuleRow(
                "platform_channel_colors",
                "rgb_order",
                "channel_colors",
                domain=domain,
                platform=component_id,
            )
            _MIGRATION_RULES[row] = fold.removed_in
        else:
            canary = True
    if canary and component_id not in _HANDLED_CHANNEL_COLORS:
        _UNHANDLED_CHANNEL_COLORS.add(component_id)


def _collect_channel_colors_fold(manifest: Any) -> SchemaHit | None:
    """Locate the manifest schema's ``light.migrate_channel_colors`` validator, or ``None``."""
    schema = getattr(manifest, "config_schema", None)
    if schema is None:
        return None
    return _schema_has_channel_colors_fold(schema)


def _schema_has_channel_colors_fold(schema: Any) -> SchemaHit | None:
    """
    Walk *schema* for ``light.migrate_channel_colors`` closures; memoised.

    Direct only when every occurrence sits on the schema's own validator
    chain; mixed placement stays nested.
    """
    memoised = _CHANNEL_COLORS_MEMO.get(id(schema))
    if memoised is not None:
        return memoised[1]
    found: SchemaHit | None = None
    visited: set[tuple[int, bool]] = set()
    stack: list[tuple[Any, bool]] = [(schema, True)]
    while stack:
        node, direct = stack.pop()
        if node is None:
            continue
        # Fold closures bypass the visited gate so a shared closure
        # lets every path vote.
        if isinstance(node, FunctionType) and node.__qualname__.startswith(
            "migrate_channel_colors."
        ):
            removed_in = _closure_removed_in(node, required=True)
            if not direct:
                found = SchemaHit(None, removed_in)
                break
            found = SchemaHit((), removed_in)
            continue
        # A fold beneath a wrapper the walk can't read would vanish.
        if _unreadable_wrapper_pair(node) is not None:
            found = SchemaHit(None)
            break
        # Keyed on placement too, so a node reachable both directly and
        # nested votes on both paths instead of by pop order.
        if (id(node), direct) in visited:
            continue
        visited.add((id(node), direct))
        # The fold has no sibling-variant guard, so a variant-scoped
        # fold stays nested rather than folding every variant's items.
        stack.extend(
            (child, direct and segment == _TRANSPARENT_SEGMENT and not variant)
            for child, segment, variant in _rename_walk_children(node)
        )
    _CHANNEL_COLORS_MEMO[id(schema)] = (schema, found)
    return found


def _rename_key_pair(node: Any) -> tuple[str, str, str | None] | None:
    """Return a ``cv.rename_key`` validator's ``(old, new, removed_in)``, else None.

    A rename validator whose closure can't be read yields a sentinel
    pair so the handled-list check fails closed instead of dropping it.
    """
    if not isinstance(node, FunctionType) or not node.__qualname__.startswith("rename_key."):
        return None
    try:
        nonlocals = _closure_nonlocals(node)
    except ValueError:
        return "<unreadable rename_key>", "<unreadable rename_key>", None
    old_key = nonlocals.get("old_key")
    new_key = nonlocals.get("new_key")
    if isinstance(old_key, str) and isinstance(new_key, str):
        return old_key, new_key, _closure_removed_in(node)
    return "<unreadable rename_key>", "<unreadable rename_key>", None


def _unreadable_wrapper_pair(node: Any) -> tuple[str, str, None] | None:
    """Sentinel pair for a rename wrapper whose closure can't be read, so its subtree fails loud."""
    if not _is_rename_wrapper(node):
        return None
    try:
        _closure_nonlocals(node)
    except ValueError:
        return "<unreadable wrapper closure>", "<unreadable wrapper closure>", None
    return None


def _closure_removed_in(node: Any, *, required: bool = False) -> str | None:
    """
    Read a validator's ``removed_in`` closure var; ``None`` when it declares none.

    ``SystemExit`` on an unreadable closure, or on an absent value when
    *required* (the validator's signature makes it mandatory upstream).
    """
    try:
        value = _closure_nonlocals(node).get("removed_in")
    except ValueError as exc:
        raise SystemExit(
            f"{node.__qualname__}: closure unreadable, removed_in lost: {exc}"
        ) from exc
    if isinstance(value, str) and value:
        return value
    if required:
        raise SystemExit(f"{node.__qualname__}: removed_in missing from the validator closure")
    return None


#: ``__qualname__`` prefixes of the migration validators the walks hunt.
_MIGRATION_VALIDATOR_PREFIXES = ("rename_key.", "migrate_channel_colors.")


def _closure_schemas(node: Any) -> Iterator[tuple[Any, None]]:
    """Yield the schema-shaped values and bare migration validators a wrapper closure holds."""
    try:
        nonlocals = _closure_nonlocals(node)
    except ValueError:
        return
    for value in nonlocals.values():
        if (
            isinstance(value, _RENAME_SCHEMA_TYPES)
            or isinstance(getattr(value, "validators", None), (list, tuple))
            or _is_rename_wrapper(value)
            or (
                isinstance(value, FunctionType)
                and value.__qualname__.startswith(_MIGRATION_VALIDATOR_PREFIXES)
            )
        ):
            yield value, None


def _typed_variant_schemas(node: Any) -> Iterator[tuple[Any, str]]:
    """Yield a ``typed_schema`` closure's variant schemas, each with its lineage tag."""
    for name, value in (_typed_schema_variants(node) or {}).items():
        yield value, f"{id(node)}:{name}"


def _ensure_list_items(node: Any) -> Iterator[tuple[Any, None]]:
    """Yield an ``ensure_list`` closure's item validator."""
    item = _ensure_list_item_validator(node)
    if item is not None:
        yield item, None


#: Schema-factory wrappers whose closures hold nested schemas worth
#: walking for migration validators, keyed on ``__qualname__`` prefix:
#: the path segment the step adds (``None`` for a placement the
#: migration engine can't address) and the reader yielding the
#: children with their ``typed_schema`` variant tag. Descent is limited
#: to these because a generic function-closure walk reaches the global
#: automation registry and from there every loaded component's schema
#: graph; every probe is also type-strict, because a codegen ``MockObj``
#: answers any getattr with a fresh truthy object (msa3xx's
#: ``typed_schema`` enum hung an unrestricted walk).
_RenameWrapperSpec = tuple[str | None, Callable[[Any], Iterator[tuple[Any, str | None]]]]

_RENAME_WRAPPERS: dict[str, _RenameWrapperSpec] = {
    "validate_automation.": (None, _closure_schemas),
    "ensure_list.": (_LIST_ITEM_SEGMENT, _ensure_list_items),
    "typed_schema.": (_TRANSPARENT_SEGMENT, _typed_variant_schemas),
    "maybe_simple_value.": (None, _closure_schemas),
}


_RENAME_WRAPPER_PREFIXES = tuple(_RENAME_WRAPPERS)


def _rename_wrapper_spec(node: Any) -> _RenameWrapperSpec | None:
    """Return the ``_RENAME_WRAPPERS`` entry *node* is an instance of, else ``None``."""
    if not isinstance(node, FunctionType):
        return None
    qualname = node.__qualname__
    if not qualname.startswith(_RENAME_WRAPPER_PREFIXES):
        return None
    return next(spec for prefix, spec in _RENAME_WRAPPERS.items() if qualname.startswith(prefix))


def _is_rename_wrapper(node: Any) -> bool:
    """Report whether *node* is a schema-factory wrapper worth descending into."""
    return _rename_wrapper_spec(node) is not None


def _rename_walk_children(node: Any) -> Iterator[tuple[Any, str | None, str | None]]:
    """
    Yield ``(child, segment, variant)`` triples worth visiting when hunting migration validators.

    *segment* is the path segment the step adds: a mapping key, the
    list-item marker, the empty transparent segment, or ``None`` for a
    placement the migration engine can't address. *variant* tags a
    ``typed_schema`` variant's or ``cv.Any`` alternative's lineage,
    ``None`` elsewhere.
    """
    validators = getattr(node, "validators", None)
    if isinstance(validators, (list, tuple)):
        alternatives = isinstance(node, (vol.Any, vol.Union))
        for index, child in enumerate(validators):
            yield child, _TRANSPARENT_SEGMENT, f"{id(node)}:{index}" if alternatives else None
    schema = node if isinstance(node, dict) else getattr(node, "schema", None)
    if isinstance(schema, dict):
        for marker, value in schema.items():
            key = getattr(marker, "schema", marker)
            yield value, key if isinstance(key, str) and key else None, None
    spec = _rename_wrapper_spec(node)
    if spec is not None:
        yield from _rename_wrapper_children(node, spec)


def _rename_wrapper_children(
    node: Any, spec: _RenameWrapperSpec
) -> Iterator[tuple[Any, str | None, str | None]]:
    """Yield a wrapper's children; an empty named read falls back to the generic closure scan."""
    segment, children = spec
    named = list(children(node))
    if named:
        for child, variant in named:
            yield child, segment, variant
        return
    # The named freevar moved upstream: scan the closure generically so
    # the pairs beneath still reach the canary as inexpressible.
    for child, variant in _closure_schemas(node):
        yield child, None, variant


def _collect_registry_members(manifest: Any) -> dict[str, bool]:
    """
    Entry keys of a ``cv.validate_registry_entry`` schema, else empty.

    A registry-backed platform schema (``remote_receiver``'s binary_sensor:
    one of ``raw`` / ``nec`` / ... per item) is mutually exclusive; the keys
    drive the editor's pick-one discriminator. Returned as a ``{key: True}``
    map so it composes with ``merge_from_platforms`` like the other collectors.
    """
    registry = _registry_from_schema(getattr(manifest, "config_schema", None))
    return dict.fromkeys(registry.keys(), True) if registry is not None else {}


def _apply_exclusive_group(entries: list[dict], members: dict[str, bool], group_id: str) -> None:
    """Tag registry-member entries so the editor renders one pick-one dropdown."""
    if not members:
        return

    def visit(entry: dict, path: tuple[str, ...]) -> None:
        if entry.get("key") in members:
            entry["exclusive_group"] = group_id

    _walk_catalog_entries(entries, visit)


@cache
def _libretiny_families() -> tuple[str, ...]:
    """
    Concrete chip families behind the ``libretiny`` umbrella, from esphome.

    Imported eagerly (not guarded) so a renamed/relocated ``FAMILY_COMPONENT``
    aborts the sync rather than silently emitting an empty list — an empty
    expansion would re-leak libretiny components onto every platform.
    """
    from esphome.components.libretiny.const import FAMILY_COMPONENT

    families = tuple(sorted(set(FAMILY_COMPONENT.values())))
    if not families:
        raise RuntimeError("esphome FAMILY_COMPONENT yielded no libretiny families")
    return families


def _expand_libretiny(platforms: Iterable[str]) -> list[str]:
    """
    Replace the ``libretiny`` umbrella token with its concrete families.

    Every ``supported_platforms`` list funnels through here, so renamed
    platform tokens also fold onto the catalog's canonical keys
    (``rp2`` → ``rp2040``, see models/boards.py).
    """
    expanded = (
        normalize_platform(name)
        for platform in platforms
        for name in (_libretiny_families() if platform == "libretiny" else (platform,))
    )
    return list(dict.fromkeys(expanded))


def _root_frameworks(schema: Any, *, component_id: str) -> frozenset[str] | None:
    """Read conjunctive framework validators on the component schema."""
    _check_framework_gate_shape()
    if isinstance(schema, vol.All):
        gates = [
            gate
            for child in schema.validators
            if (gate := _root_frameworks(child, component_id=component_id)) is not None
        ]
        return frozenset.intersection(*gates) if gates else None
    if _is_framework_gate(schema):
        try:
            frameworks = _closure_nonlocals(schema)["frameworks"]
        except (KeyError, ValueError) as exc:
            # SystemExit bypasses build_catalog's per-file exception handler.
            raise SystemExit(
                f"{component_id}: {schema.__module__}.{schema.__qualname__} "
                f"has an unreadable 'frameworks' closure ({exc}). Update _root_frameworks."
            ) from exc
        return frozenset(frameworks)
    return None


def _is_framework_gate(schema: Any) -> bool:
    """Whether *schema* is a validator built by ``cv.only_with_framework``."""
    return getattr(schema, "__module__", None) == "esphome.config_validation" and getattr(
        schema, "__qualname__", ""
    ).startswith("only_with_framework.")


@cache
def _check_framework_gate_shape() -> None:
    """Fail the sync when ``cv.only_with_framework`` builds a gate ``_is_framework_gate`` misses."""
    import esphome.config_validation as cv

    gate = cv.only_with_framework("zephyr")
    if not _is_framework_gate(gate):
        raise SystemExit(
            f"cv.only_with_framework now returns {gate.__module__}.{gate.__qualname__}; "
            "update _is_framework_gate."
        )


@cache
def _platform_framework_pairs() -> tuple[tuple[str, str], ...]:
    """Read ESPHome's supported platform/framework pairs."""
    try:
        from esphome.const import PlatformFramework
    except ImportError as exc:
        _LOGGER.warning(
            "Cannot import esphome.const.PlatformFramework (%s). "
            "Skipping framework-based catalog constraints.",
            exc,
        )
        return ()
    return tuple(pair.value for pair in PlatformFramework)


def _is_framework_dependency(framework: str, platform: str, loader: Any) -> bool:
    """Check whether the platform auto-loads this framework without a YAML block."""
    manifest = loader.get_component(framework)
    target = loader.get_component(platform)
    return (
        manifest is not None
        and getattr(manifest, "config_schema", None) is None
        and target is not None
        and framework in _resolve_auto_load(target.auto_load, platform)
    )


def _apply_framework_constraints(
    dependencies: list[str],
    frameworks: frozenset[str] | None,
    platforms: list[str],
    *,
    component_id: str,
) -> tuple[set[str], list[str]]:
    """Project framework gates onto chips and identify their implicit dependencies."""
    pairs = _platform_framework_pairs()
    loader = _get_esphome_loader()
    if not pairs or loader is None:
        return set(), platforms
    implicit_pairs = {
        (platform, framework)
        for platform, framework in pairs
        if framework in dependencies
        and framework not in _target_platform_names()
        and _is_framework_dependency(framework, platform, loader)
    }
    implicit = {framework for _, framework in implicit_pairs}
    if frameworks is None and not implicit:
        return implicit, platforms
    compatible = _expand_libretiny(
        platform
        for platform, framework in pairs
        if (frameworks is None or framework in frameworks)
        and (not implicit or (implicit <= {framework} and (platform, framework) in implicit_pairs))
    )
    if platforms:
        compatible = [platform for platform in platforms if platform in compatible]
    if not compatible:
        # The per-file exception handler must not swallow a fatal catalog error.
        raise SystemExit(
            f"{component_id}: framework and platform constraints are disjoint "
            f"(frameworks {sorted(frameworks) if frameworks is not None else 'any'}, "
            f"implicit framework dependencies {sorted(implicit)}, platforms {platforms or 'any'})"
        )
    return implicit, compatible


def _derive_supported_platforms(
    component_id: str,
    dependencies: list[str],
    introspection: dict[str, Any],
) -> list[str]:
    """Return the list of target chips this component runs on.

    Target-platform components (``esp32``, ``rp2040``, ...) report
    themselves. Otherwise, dependencies that match ``_TARGET_PLATFORMS``
    are surfaced — ``esp32_ble_tracker`` depends on ``esp32`` so we
    return ``["esp32"]``; most components have no platform-specific
    deps and return ``[]`` (treated as "all platforms"). A ``libretiny``
    dependency (or the umbrella component itself) expands to its families.
    """
    if introspection.get("is_target_platform"):
        return _expand_libretiny([component_id])
    return _expand_libretiny(d for d in dependencies if d in _TARGET_PLATFORMS or d == "libretiny")


def _auto_load_closure(component_id: str) -> set[str]:
    """Walk ``AUTO_LOAD`` chains starting from *component_id*."""
    seen: set[str] = set()
    queue = [component_id]
    while queue:
        cid = queue.pop()
        for item in introspect_component(cid).get("auto_load") or []:
            if item not in seen:
                seen.add(item)
                queue.append(item)
    return seen


def _multi_instance_targets(components: list[dict]) -> set[str]:
    """
    Component names that can exist more than once.

    An id reference to one is a user pick, not auto-resolved. Platform
    domains plus every ``multi_conf`` component and what it ``provides``
    (so a base interface is caught via its providers, ``rc522`` via
    ``rc522_spi``).
    """
    multi: set[str] = set(_PLATFORM_DOMAINS)
    for comp in components:
        if comp.get("multi_conf"):
            multi.add(comp["id"].rsplit(".", 1)[-1])
            multi.update(comp.get("provides") or [])
    return multi


def _apply_auto_loaded_reference_advanced(
    entries: list[dict], auto_loaded: set[str], multi_instance: set[str]
) -> None:
    """
    Mark an optional ``*_id`` reference to a self-AUTO_LOADed singleton advanced.

    ``web_server`` auto-creates its ``web_server_base``, so the id is
    auto-resolved and stays off the main form. Required references and
    multi-instance targets keep their picker. Re-sorts any list whose
    child was promoted, since this runs after ``_sort_entries`` and the
    flag feeds its non-advanced-first key. Pure (takes the closure +
    multi-instance set) so it tests without esphome.
    """
    if not auto_loaded:
        return
    promoted = False
    for entry in entries:
        ref = entry.get("references_component")
        if (
            ref in auto_loaded
            and ref not in multi_instance
            and not entry.get("required")
            and (entry.get("key") or "").endswith("_id")
        ):
            entry["advanced"] = True
            promoted = True
        if inner := entry.get("config_entries"):
            _apply_auto_loaded_reference_advanced(inner, auto_loaded, multi_instance)
    if promoted:
        entries[:] = _sort_entries(entries)


def _apply_auto_loaded_reference_advanced_all(components: list[dict]) -> None:
    """Mark every component's auto-generated singleton-base id references advanced."""
    multi_instance = _multi_instance_targets(components)
    for comp in components:
        closure = _auto_load_closure(comp["id"].rsplit(".", 1)[-1])
        _apply_auto_loaded_reference_advanced(
            comp.get("config_entries") or [], closure, multi_instance
        )


@cache
def _implicit_dependencies() -> frozenset[str]:
    """
    Return components implicitly satisfied by configuring any transport.

    A device must declare exactly one networking transport (wifi /
    ethernet / openthread / host) and ESPHome auto-loads ``network``
    (plus its own ``AUTO_LOAD`` chain) from whichever transport the
    user picks. Components in the *intersection* of every transport's
    closure are guaranteed to be resolved no matter which one was
    chosen, so we drop them from each component's surface
    ``dependencies``. Without this filter the catalog would prompt
    the frontend to warn about a missing ``network:`` block even
    when ``wifi:`` is already configured.
    """
    if not _NETWORK_TRANSPORTS:
        return frozenset()
    closures = [_auto_load_closure(t) for t in _NETWORK_TRANSPORTS]
    if not all(closures):
        # Introspection failed for at least one transport — fall back
        # to no filtering rather than risk dropping real deps.
        return frozenset()
    return frozenset(set.intersection(*closures))


# ---------------------------------------------------------------------------
# Automation catalog
# ---------------------------------------------------------------------------


# Per-domain catalog of registry entries (action / condition / trigger
# / effect) found in a single schema file.
_AutomationRegistries = dict[str, dict[str, dict]]


# ``then:`` / ``else:`` / ``while.then:`` etc. are placeholders for
# the recursive action list — the frontend renders them as nested
# action lists, not form fields. Same for the boolean-gate keys
# ``condition`` / ``all`` / ``any`` on control-flow actions, which
# the editor renders as a condition tree.
_ACTION_LIST_KEYS: frozenset[str] = frozenset({"then", "else"})

# ESPHome registers ``not`` with ``validate_potentially_and_condition``
# (a single condition or a list wrapped in an implicit ``and``), so its
# schema body carries ``registry: condition`` but lacks the ``is_list``
# flag the other combinators have. Treat it as list-accepting so the
# editor renders its nested condition tree.
_LIST_CONDITIONS_WITHOUT_IS_LIST: frozenset[str] = frozenset({"not"})


# Pretty labels for the small set of esphome.json ``core`` registry
# entries — the schema doesn't carry human names for those. Anything
# not in the table falls back to ``key.replace("_", " ").title()``.
_CORE_AUTOMATION_LABELS: dict[str, str] = {
    "delay": "Delay",
    "if": "If",
    "while": "While",
    "repeat": "Repeat",
    "wait_until": "Wait until",
    "lambda": "Lambda",
    "and": "And",
    "or": "Or",
    "not": "Not",
    "xor": "Xor",
    "all": "All",
    "any": "Any",
    "for": "For",
}


# Default docs URLs for the core automation registry — the schema's
# ``docs`` field is sometimes empty / generic so we point both at
# the canonical Automations page on esphome.io. Component-scoped
# actions / conditions get their docs_url from the schema's
# ``See also`` link via :func:`clean_docs`.
_CORE_AUTOMATION_DOCS = "https://esphome.io/automations/actions"

# Schema-bundle field recording an action/condition's ``maybe_simple_value`` key.
_SCHEMA_MAYBE_FIELD = "maybe"


def build_automations(  # noqa: C901
    *,
    schema_dir: Path,
    component_ids: set[str],
    restrictive_references: set[tuple[str, str]],
    component_docs: Mapping[str, str] | None = None,
    registry_groups: dict[str, dict[str, list[dict[str, Any]]]] | None = None,
    registry_refined: dict[str, dict[str, dict[tuple[str, ...], RefinedType]]] | None = None,
    registry_ranges: dict[str, dict[str, dict[tuple[str, ...], tuple[int | float, int | float]]]]
    | None = None,
) -> dict[str, list[dict]]:
    """
    Walk every schema file and emit the automation catalog.

    Returns a dict with ``triggers`` / ``actions`` / ``conditions`` /
    ``light_effects`` / ``filters`` lists. Parameter schemas come
    out in the same ``ConfigEntry[]`` shape the component catalog
    uses, so the frontend renders both through one form pipeline.

    *component_ids* is the set of ids in the just-built component
    catalog (``switch.template``, ``display.ssd1306_i2c``, …).
    Used to decide whether a schema's ``<stem>.<base>`` top_key
    encodes a real platform (the flipped ``<base>.<stem>`` exists
    as a component) or just an organisational namespace
    (``page.display`` ⇒ no ``display.page`` component, so actions
    surface against the bare ``display`` domain).

    *restrictive_references* is :func:`_restrictive_references` output
    for the component catalog: the ``(component, class)`` pairs some
    candidate fails. Every automation ``references_class`` outside it
    is stripped, so an empty set strips them all.

    *registry_groups* is :func:`_collect_automation_registry_groups`
    output; matching actions / conditions gain ``required_groups``
    and their group members are promoted off ``advanced``.

    *registry_refined* is :func:`_collect_automation_refined_types`
    output; matching actions / conditions get their entry types
    promoted from the live registry schemas.

    *registry_ranges* is :func:`_collect_automation_field_ranges`
    output; matching numeric entries gain ``range`` bounds.
    """
    triggers: list[dict] = []
    actions: list[dict] = []
    conditions: list[dict] = []
    effects: list[dict] = []
    filters_by_domain: dict[str, list[dict]] = {}

    # Domains that host platform components (``sensor`` from
    # ``sensor.template``, ``display`` from ``display.ssd1306``, …);
    # gates the action/condition id flip in :func:`_automation_id_prefix`.
    # Derived from the just-built component set, not ``_PLATFORM_DOMAINS``,
    # so the flip decision rests on the same evidence as ``_automation_domain``.
    platform_domains = _domains_from_ids(component_ids)

    for path in iter_schema_files(schema_dir):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            _LOGGER.exception("Failed to read %s", path.name)
            continue
        for top_key, section in raw.items():
            if not isinstance(section, dict) or section.get("alias_of"):
                continue
            # ``top_key`` is the schema's raw ``<stem>.<base>`` form
            # (e.g. ``template.switch``). ``wire_prefix`` flips it to
            # ESPHome's registered ``<base>.<stem>`` action/condition id
            # (``switch.template.publish``); ``domain`` is the canonical
            # component id for the metadata field matched against the
            # YAML scoping set.
            domain = _automation_domain(top_key, component_ids=component_ids)
            wire_prefix = _automation_id_prefix(top_key, platform_domains=platform_domains)
            # Component-scoped action / condition registries.
            for name, body in (section.get("action") or {}).items():
                entry = _convert_automation_action(
                    top_key=top_key,
                    domain=domain,
                    wire_prefix=wire_prefix,
                    name=name,
                    body=body,
                    schema_dir=schema_dir,
                )
                if entry is not None:
                    actions.append(entry)
            for name, body in (section.get("condition") or {}).items():
                entry = _convert_automation_condition(
                    top_key=top_key,
                    domain=domain,
                    wire_prefix=wire_prefix,
                    name=name,
                    body=body,
                    schema_dir=schema_dir,
                )
                if entry is not None:
                    conditions.append(entry)
            # Light effect registry (only present on light.json).
            for name, body in (section.get("effects") or {}).items():
                entry = _convert_light_effect(
                    name=name,
                    body=body,
                    schema_dir=schema_dir,
                )
                if entry is not None:
                    effects.append(entry)
            # Filter registry — sensor / binary_sensor / text_sensor
            # each carry their own filter registry under a ``filter:``
            # subsection (sensor has 27, binary_sensor 8, text_sensor
            # 7). ``applies_to`` tracks the originating domain so the
            # frontend renderer scopes the per-row picker against the
            # parent component's domain. #941.
            for name, body in (section.get("filter") or {}).items():
                entry = _convert_filter(
                    name=name,
                    body=body,
                    domain=top_key,
                    schema_dir=schema_dir,
                )
                if entry is not None:
                    filters_by_domain.setdefault(top_key, []).append(entry)
            # Triggers — surfaced through CONFIG_SCHEMA's config_vars
            # (and any other ``_SCHEMA`` the file declares).
            triggers.extend(
                _extract_triggers_from_section(
                    top_key=top_key,
                    domain=domain,
                    section=section,
                    schema_dir=schema_dir,
                )
            )

    actions = _dedupe_by_id(actions)
    conditions = _dedupe_by_id(conditions)
    effects = _dedupe_by_id(effects)
    _apply_registry_signals(
        {
            "action": actions,
            "condition": conditions,
            "light_effect": effects,
            # Per domain, before _dedupe_filters merges ids across domains.
            **{f"{domain}.filter": items for domain, items in filters_by_domain.items()},
        },
        registry_refined or {},
        registry_ranges or {},
        registry_groups or {},
    )
    triggers = _drop_platform_trigger_twins(_dedupe_by_id(triggers))
    _link_undocumented_triggers(triggers, component_docs or {})
    automations = {
        "triggers": triggers,
        "actions": actions,
        "conditions": conditions,
        "light_effects": effects,
        # Schema files iterate sorted, so binary_sensor's body wins a shared id.
        "filters": _dedupe_filters([f for items in filters_by_domain.values() for f in items]),
    }
    _prune_automation_reference_classes(automations, restrictive_references)
    return automations


def _apply_registry_signals(
    entries_by_kind: dict[str, list[dict]],
    refined: dict[str, Any],
    ranges: dict[str, Any],
    groups: dict[str, Any],
) -> None:
    """Overlay live registry types, ranges and required groups onto each automation kind."""
    for kind, entries in entries_by_kind.items():
        _apply_automation_refined_types(entries, refined.get(kind))
        # After refinement: the range gate reads the entry's final type.
        _apply_automation_field_ranges(entries, ranges.get(kind))
        if kind in _REQUIRED_GROUP_KINDS:
            _apply_automation_required_groups(entries, groups.get(kind))


def _automation_domain(top_key: str, *, component_ids: set[str]) -> str:
    """
    Return the canonical component id for automation entries from *top_key*.

    Flips the schema's raw ``<stem>.<base>`` shape (e.g.
    ``template.switch``) into the codebase-canonical
    ``<base>.<stem>`` form (``switch.template``) that the
    component catalog already uses — but only when the flipped
    id actually exists in *component_ids*. When it doesn't, the
    dotted prefix is an organisational namespace in the schema
    rather than a real platform (``page.display`` has no
    ``display.page`` component; ``date.datetime`` has no
    ``datetime.date`` component — these are sub-feature /
    type-discriminator namespaces) and we flatten to bare
    ``<base>`` so the action surfaces whenever the base domain
    is configured. Bare top_keys pass through unchanged.
    """
    if top_key == "core":
        return "core"
    if "." in top_key:
        stem, base = top_key.split(".", 1)
        canonical = f"{base}.{stem}"
        if canonical in component_ids:
            return canonical
        return base
    return top_key


def _automation_id_prefix(top_key: str, *, platform_domains: set[str]) -> str:
    """
    ESPHome wire prefix for an automation id from the schema *top_key*.

    The schema dumps platform-scoped registries reversed
    (``template.sensor``); ESPHome registers them ``<domain>.<platform>``
    (``sensor.template.publish``). Flip when the base token is a real
    platform domain; otherwise the dotted prefix is an in-component
    namespace (``esp_ldo.voltage``, ``espnow.peer``), kept verbatim.
    """
    if top_key == "core" or "." not in top_key:
        return top_key
    stem, base = top_key.split(".", 1)
    return f"{base}.{stem}" if base in platform_domains else top_key


def _automation_required_groups(
    group_index: dict[str, list[dict[str, Any]]] | None,
    qualified: str,
    config_entries: list[dict],
) -> list[dict[str, Any]]:
    """
    Live-registry ``required_groups`` for the *qualified* automation id.

    Groups with keys outside *config_entries* are dropped — ``if``'s
    ``then`` / ``condition`` groups live on the control-flow editor,
    not the params form.
    """
    groups = (group_index or {}).get(qualified)
    if not groups:
        return []
    keys = {e["key"] for e in config_entries}
    return [dict(g) for g in groups if all(k in keys for k in g["keys"])]


def _apply_automation_required_groups(
    entries: list[dict],
    group_index: dict[str, list[dict[str, Any]]] | None,
) -> None:
    """
    Stamp live-registry ``required_groups`` onto built actions / conditions.

    Mirrors the component path's ``_apply_required_groups``: members are
    promoted off ``advanced`` and their descriptions gain the constraint hint.
    Members also drop per-field ``required`` — the group is the requirement,
    but the bundle stamps ``Required`` on a preferred alias (``action`` on
    ``homeassistant.service``), which would flag a legitimately blank sibling.
    """
    for entry in entries:
        groups = _automation_required_groups(group_index, entry["id"], entry["config_entries"])
        if not groups:
            continue
        members = {key for g in groups for key in g["keys"]}
        promoted = _promote_constraint_members(entry["config_entries"], groups)
        for e in promoted:
            if e["key"] in members:
                e["required"] = False
        entry["config_entries"] = [_strip_entry_defaults(e) for e in promoted]
        entry["required_groups"] = groups
        _annotate_constraint_descriptions(entry)


def _apply_automation_refined_types(
    entries: list[dict],
    refined_index: dict[str, dict[tuple[str, ...], RefinedType]] | None,
) -> None:
    """Promote automation entry types from the live registry schemas."""
    if not refined_index:
        return
    for entry in entries:
        refined = refined_index.get(entry["id"])
        if refined:
            _apply_refined_types(entry["config_entries"], refined, entry["id"])


def _apply_automation_field_ranges(
    entries: list[dict],
    ranges_index: dict[str, dict[tuple[str, ...], tuple[int | float, int | float]]] | None,
) -> None:
    """Overlay live registry ``vol.Range`` bounds onto automation entries."""
    if not ranges_index:
        return
    for entry in entries:
        ranges = ranges_index.get(entry["id"])
        if ranges:
            _apply_field_ranges(entry["config_entries"], ranges, entry["id"])


def _convert_automation_action(
    *,
    top_key: str,
    domain: str,
    wire_prefix: str,
    name: str,
    body: dict,
    schema_dir: Path,
) -> dict | None:
    """Build one ``AutomationAction`` dict from a schema registry entry."""
    if not isinstance(body, dict):
        return None
    docs = clean_docs(body.get("docs"))
    schema = body.get("schema") if isinstance(body.get("schema"), dict) else None
    config_entries, accepts_action_list, condition_gate_keys = _extract_automation_param_schema(
        schema, schema_dir
    )
    has_branches = bool(body.get("is_list")) and _is_branch_item_schema(schema, schema_dir)
    if body.get("is_list") and not has_branches and _has_choice_keys(schema, schema_dir):
        msg = f"{top_key}.{name}: list item pairs 'if' with 'then' but is not a branch list"
        raise RuntimeError(msg)
    if has_branches:
        # The item keys are the branch shape, not fields; only ``else`` is an action list.
        config_entries = []
        accepts_action_list = [k for k in accepts_action_list if k != _BRANCH_ACTIONS_KEY]
    # Stabilise the ordering — ``then`` always precedes ``else`` so
    # the wire shape doesn't churn across syncs.
    accepts_action_list = sorted(
        accepts_action_list,
        key=lambda k: (k != "then", k),
    )
    has_condition_gate = bool(condition_gate_keys)
    is_control_flow = (
        any(k in _ACTION_LIST_KEYS for k in accepts_action_list)
        or has_condition_gate
        or has_branches
    )
    has_else_branch = "else" in (accepts_action_list or [])
    qualified = f"{wire_prefix}.{name}" if top_key != "core" else name
    config_entries, scalar_shorthand_key = _resolve_automation_lambda(
        top_key=top_key,
        name=name,
        schema=schema,
        docs=docs,
        config_entries=config_entries,
        body=body,
        schema_dir=schema_dir,
    )
    return {
        "id": qualified,
        "name": _automation_label(domain, name, docs.name),
        "description": docs.text,
        "docs_url": docs.url or _CORE_AUTOMATION_DOCS,
        "domain": domain,
        "config_entries": [_strip_entry_defaults(e) for e in config_entries],
        "is_control_flow": is_control_flow,
        "has_else_branch": has_else_branch,
        "has_condition_gate": has_condition_gate,
        "condition_gate_keys": condition_gate_keys,
        "has_branches": has_branches,
        "accepts_action_list": accepts_action_list,
        "scalar_shorthand_key": scalar_shorthand_key,
        **_scalar_body_fields(schema, body),
    }


def _is_branch_item_schema(schema: dict | None, schema_dir: Path) -> bool:
    """Whether a list item schema is a ``{if: <condition>, then: <actions>}`` choice."""
    if not schema:
        return False
    merged = _merge_extends_config_vars(schema, schema_dir)[0]
    cond = merged.get(_BRANCH_CONDITION_KEY)
    then = merged.get(_BRANCH_ACTIONS_KEY)
    if not isinstance(cond, dict) or not isinstance(then, dict):
        return False
    return cond.get("registry") == "condition" and _is_action_list_var(then)


def _has_choice_keys(schema: dict | None, schema_dir: Path) -> bool:
    """Whether a list item schema carries both ``if`` and ``then`` keys, whatever their types."""
    if not schema:
        return False
    merged = _merge_extends_config_vars(schema, schema_dir)[0]
    return _BRANCH_CONDITION_KEY in merged and _BRANCH_ACTIONS_KEY in merged


def _is_action_list_var(raw: dict) -> bool:
    """Whether a config var takes an action list (a trigger or the action registry)."""
    rtype = raw.get("type")
    return rtype == "trigger" or (rtype == "registry" and raw.get("registry") == "action")


def _convert_automation_condition(
    *,
    top_key: str,
    domain: str,
    wire_prefix: str,
    name: str,
    body: dict,
    schema_dir: Path,
) -> dict | None:
    """Build one ``AutomationCondition`` dict from a schema registry entry."""
    if not isinstance(body, dict):
        return None
    docs = clean_docs(body.get("docs"))
    schema = body.get("schema") if isinstance(body.get("schema"), dict) else None
    config_entries, _accepts_action_list, _has_condition_gate = _extract_automation_param_schema(
        schema, schema_dir
    )
    qualified = f"{wire_prefix}.{name}" if top_key != "core" else name
    # Boolean combinators have ``is_list: true`` + ``registry:
    # condition`` directly on the body, not inside a ``schema``.
    is_condition = body.get("registry") == "condition"
    accepts_condition_list = is_condition and (
        bool(body.get("is_list")) or qualified in _LIST_CONDITIONS_WITHOUT_IS_LIST
    )
    config_entries, scalar_shorthand_key = _resolve_automation_lambda(
        top_key=top_key,
        name=name,
        schema=schema,
        docs=docs,
        config_entries=config_entries,
        body=body,
        schema_dir=schema_dir,
    )
    return {
        "id": qualified,
        "name": _automation_label(domain, name, docs.name),
        "description": docs.text,
        "docs_url": docs.url or _CORE_AUTOMATION_DOCS,
        "domain": domain,
        "config_entries": [_strip_entry_defaults(e) for e in config_entries],
        "accepts_condition_list": accepts_condition_list,
        "scalar_shorthand_key": scalar_shorthand_key,
        **_scalar_body_fields(schema, body),
    }


def _scalar_shorthand_key(body: dict, schema_dir: Path) -> str | None:
    """
    Return the config key a bare-scalar shorthand maps to.

    The schema bundle records ESPHome's ``maybe_simple_value`` key on the
    registry body's ``maybe`` field (``logger.log`` → ``format``,
    ``light.turn_on`` → ``id``); absent for actions with no scalar shorthand.

    Single-id actions (``switch.toggle`` …) wrap their schema with
    ``maybe_simple_id`` through a shared base (``switch.SWITCH_ACTION_SCHEMA``),
    so the ``maybe`` lives on the *extended* schema, not the action body —
    follow ``extends`` to surface it. Entries with no ``maybe`` anywhere
    (``time.has_time``, whose sole field is a real ``id`` mapping) stay
    ``None`` and must render as a mapping.
    """
    maybe = body.get(_SCHEMA_MAYBE_FIELD)
    if isinstance(maybe, str):
        return maybe
    # Component config vars can carry a non-dict ``schema`` node
    # (pin fields use ``schema: true``); only a mapping has extends.
    schema_node = body.get("schema")
    if not isinstance(schema_node, dict):
        return None
    for ref in schema_node.get("extends") or []:
        inherited = _resolve_extends_maybe(ref, schema_dir)
        if inherited is not None:
            return inherited
    return None


def _is_scalar_extends_schema(schema: dict | None) -> bool:
    """Return True when *schema* extends only scalar primitives (no config_vars)."""
    if not schema or schema.get("config_vars"):
        return False
    extends = schema.get("extends") or []
    return bool(extends) and all(_scalar_type_for_extends_ref(ref) is not None for ref in extends)


# Registry id for the ``lambda`` filter / effect. The schema bundle
# carries no schema for it (just docs), so we recognise it by id and
# tag the catalog entry with ``value_type="lambda"`` so the frontend
# can route to its lambda editor through the same dispatch table as
# the other scalar types.
_LAMBDA_REGISTRY_ID = "lambda"

# Docs anchor for the lambda action / condition help link.
_CORE_LAMBDA_DOCS = "https://esphome.io/automations/templates#config-lambda"


def _resolve_automation_lambda(
    *,
    top_key: str,
    name: str,
    schema: dict | None,
    docs: CleanedDocs,
    config_entries: list[dict],
    body: dict,
    schema_dir: Path,
) -> tuple[list[dict], str | None]:
    """Resolve an action/condition's ``(config_entries, scalar_shorthand_key)``.

    For the core ``lambda`` action and condition, substitute a synthesized
    ``LAMBDA`` field; for everything else, pass the extracted entries through
    with the body's ordinary scalar-shorthand key.

    ESPHome's ``lambda`` action and condition take a single bare C++ block
    (``- lambda: |- ...``) with no named params, so the schema bundle carries
    no ``schema`` and the param extractor yields no ``config_entries`` —
    leaving the visual editor with only the description and no field to edit
    the body (#1119). Recognise it by id the same way the ``lambda`` filter /
    effect does (see ``_LAMBDA_REGISTRY_ID``) and emit one ``LAMBDA`` entry
    keyed ``lambda`` — the same shape the sensor's ``lambda:`` config var has
    — so the existing form pipeline renders the lambda editor. Route the bare
    scalar through that key via ``scalar_shorthand_key`` so the writer
    collapses it back to ``lambda: |- ...`` on save.
    """
    if top_key == "core" and name == _LAMBDA_REGISTRY_ID and schema is None:
        entry = {
            "key": _LAMBDA_REGISTRY_ID,
            "type": "lambda",
            "label": "Lambda",
            "description": docs.text or None,
            "required": True,
            "help_link": _CORE_LAMBDA_DOCS,
        }
        return [entry], _LAMBDA_REGISTRY_ID
    return config_entries, _scalar_shorthand_key(body, schema_dir)


def _scalar_value_extras(value_type: str | None, schema: dict | None, body: dict) -> dict:
    """Return the ``templatable`` / ``duration_min_unit`` fields of a scalar value."""
    extras: dict[str, Any] = {}
    if body.get("templatable"):
        extras["templatable"] = True
    if value_type == "time_period" and (unit := _duration_min_unit_for_schema(schema)):
        extras["duration_min_unit"] = unit
    return extras


def _scalar_body_fields(schema: dict | None, body: dict) -> dict[str, Any]:
    """Return the value fields of a scalar-bodied action / condition, else ``{}``."""
    if schema is None or not _is_scalar_extends_schema(schema):
        return {}
    value_type = _scalar_type_for_extends_ref(schema["extends"][0])
    return {"value_type": value_type, **_scalar_value_extras(value_type, schema, body)}


def _scalar_value_type_for_schema(name: str, schema: dict | None) -> str | None:
    """
    Return the scalar primitive the schema accepts, or None.

    Covers a pure scalar (``delayed_on: 50ms``), whose schema only
    ``extends`` a scalar primitive, and the polymorphic
    ``cv.Any(scalar, Schema({...}))`` form, whose mapping side sits in
    ``config_vars`` (``delayed_on_off``) or behind another ``extends`` ref
    (``heartbeat``). The mapping side still yields ``config_entries``.
    """
    if name == _LAMBDA_REGISTRY_ID and not schema:
        return _LAMBDA_REGISTRY_ID
    for ref in (schema or {}).get("extends") or []:
        if (scalar := _scalar_type_for_extends_ref(ref)) is not None:
            return scalar
    return None


# ``vol.Coerce`` target type -> the ``value_type`` string; the whole
# vocabulary, no per-validator allowlist. Keyed on ``object`` since
# ``Coerce.type`` may be a callable (which just misses the lookup).
_PY_TYPE_TO_VALUE_TYPE: dict[object, str] = {float: "float", int: "integer", str: "string"}


def _classify_scalar_validator(validator: Any, _depth: int = 0) -> str | None:
    """
    Derive the scalar value type a (possibly wrapped) validator accepts, or None.

    Reads the ``vol.Coerce`` target (``cv.float_`` is ``Coerce(float)``), peeling
    ``Schema`` / ``templatable`` / ``All`` wrappers. ``vol.Any`` is left alone so
    a scalar-or-list filter stays unclassified; depth guard stops cycles.
    """
    if validator is None or _depth > 8:
        return None
    if isinstance(validator, vol.Coerce):
        return _PY_TYPE_TO_VALUE_TYPE.get(validator.type)
    inner = getattr(validator, "schema", None)
    if inner is not None and inner is not validator:
        return _classify_scalar_validator(inner, _depth + 1)
    # Recurse into a templatable closure's plain-side inner or an All
    # refinement chain. Any is deliberately skipped (a scalar-or-list
    # filter stays None).
    children: tuple[Any, ...] = ()
    if (templatable_inner := _templatable_inner(validator)) is not None:
        children = (templatable_inner,)
    elif isinstance(validator, vol.All):
        children = tuple(validator.validators)
    for child in children:
        found = _classify_scalar_validator(child, _depth + 1)
        if found:
            return found
    return None


@cache
def _filter_value_type_live(domain: str, name: str) -> str | None:
    """
    Recover a filter's scalar value type from the live ``FILTER_REGISTRY``.

    The bundle dumps templatable scalar filters (``multiply`` / ``offset``)
    type-less, so introspect the registered validator. None if not a scalar.
    """
    if (registry_ref := _OPTIONAL_AUTOMATION_REGISTRIES.get(f"{domain}.filter")) is None:
        raise SystemExit(
            f"{domain} has a filter registry missing from _OPTIONAL_AUTOMATION_REGISTRIES"
        )
    module_name, attr = registry_ref
    try:
        registry = getattr(importlib.import_module(module_name), attr, None)
        if registry is None or name not in registry:
            return None
        schema = getattr(registry[name], "schema", None)
    except Exception:
        return None
    return _classify_scalar_validator(schema)


def _convert_registry_entry(
    *,
    name: str,
    body: dict,
    label_domain: str,
    applies_to: list[str],
    schema_dir: Path,
    live_value_type: str | None = None,
) -> dict | None:
    """
    Build a registry catalog dict (id, name, config_entries, applies_to, value_type).

    ``live_value_type`` is a fallback the caller recovered by live
    introspection for scalar entries the schema bundle dumps type-less
    (templatable ``multiply`` / ``offset``); used only when the bundle
    schema yields no ``value_type``.
    """
    if not isinstance(body, dict):
        return None
    docs = clean_docs(body.get("docs"))
    schema = body.get("schema") if isinstance(body.get("schema"), dict) else None
    value_type = _scalar_value_type_for_schema(name, schema) or live_value_type
    # A pure scalar (``delayed_on: 50ms``) has no mapping side, so no entries.
    config_entries, _alist, _hcg = _extract_automation_param_schema(schema, schema_dir)
    # ``templatable`` lets the frontend offer a lambda toggle on the scalar
    # value (``multiply: !lambda``). Omitted when false.
    return {
        "id": name,
        "name": _automation_label(label_domain, name, docs.name),
        "config_entries": [_strip_entry_defaults(e) for e in config_entries],
        "applies_to": applies_to,
        "value_type": value_type,
        **_scalar_value_extras(value_type, schema, body),
    }


# Shared by `_automation_label` (producer) and `_dedupe_filters`
# (multi-domain prefix stripper).
_AUTOMATION_LABEL_SEPARATOR = " → "


def _convert_filter(
    *,
    name: str,
    body: dict,
    domain: str,
    schema_dir: Path,
) -> dict | None:
    """Build one ``Filter`` dict from a ``<domain>.filter`` registry entry."""
    return _convert_registry_entry(
        name=name,
        body=body,
        label_domain=domain,
        applies_to=[domain],
        schema_dir=schema_dir,
        live_value_type=_filter_value_type_live(domain, name),
    )


def _dedupe_filters(filters: list[dict]) -> list[dict]:
    """
    Merge filters sharing an ``id`` across domains; union ``applies_to``.

    The body with ``config_entries`` wins and takes the other's missing
    scalar value typing (sensor ``timeout`` vs binary_sensor's scalar).

    Multi-domain merges strip the ``"<Domain> → "`` prefix from the
    display name since it would otherwise read wrong in whichever
    domain the user is editing (``lambda`` under ``sensor:`` would
    show "Binary Sensor → Lambda" otherwise).
    """
    by_id: dict[str, dict] = {}
    for f in filters:
        existing = by_id.get(f["id"])
        if existing is None:
            by_id[f["id"]] = f
            continue
        merged_applies_to = sorted({*existing.get("applies_to", []), *f.get("applies_to", [])})
        other = f
        if f.get("config_entries") and not existing.get("config_entries"):
            existing, other = f, existing
            by_id[existing["id"]] = existing
        elif f.get("config_entries") and f["config_entries"] != existing["config_entries"]:
            _LOGGER.warning("filter %s has different fields per domain; keeping the first", f["id"])
        for key in ("value_type", "duration_min_unit"):
            if other.get(key) and not existing.get(key):
                existing[key] = other[key]
        # A lambda is only offered when every merged domain's scalar takes one.
        if not other.get("templatable"):
            existing.pop("templatable", None)
        existing["applies_to"] = merged_applies_to
        # Multi-domain entry: strip the "<Domain> → " prefix so the
        # bare name reads correctly regardless of editing context.
        name = existing.get("name") or ""
        if len(merged_applies_to) > 1 and _AUTOMATION_LABEL_SEPARATOR in name:
            existing["name"] = name.split(_AUTOMATION_LABEL_SEPARATOR, 1)[1]
    return list(by_id.values())


def _convert_light_effect(
    *,
    name: str,
    body: dict,
    schema_dir: Path,
) -> dict | None:
    """Build one ``LightEffect`` dict from a light.effects registry entry."""
    return _convert_registry_entry(
        name=name,
        body=body,
        label_domain="light",
        applies_to=resolve_light_effects_applies_to(name, schema_dir),
        schema_dir=schema_dir,
    )


def _automation_schema_dict(validator: Any) -> dict | None:
    """Return a trigger validator's extra-keys schema via ``SCHEMA_EXTRACT``, or None.

    ``automation.validate_automation`` returns a closure that yields its
    own ``AUTOMATION_SCHEMA``-extended schema when called with the
    ``SCHEMA_EXTRACT`` sentinel (the same hook ESPHome's schema dumper
    uses). A ``then`` key marks it as an automation rather than some
    other callable that happens to live under an ``on_*`` key.
    """
    from esphome import config_validation as cv

    if not callable(validator):
        return None
    try:
        extracted = validator(cv.SCHEMA_EXTRACT)
    except Exception:
        return None
    schema = getattr(extracted, "schema", extracted)
    if not isinstance(schema, dict):
        return None
    if not any((k.schema if hasattr(k, "schema") else str(k)) == "then" for k in schema):
        return None
    return schema


def _validate_automation_single(validator: Any) -> bool | None:
    """Read the ``single`` flag off a ``validate_automation`` closure, or None.

    ``single=True`` means ESPHome accepts exactly one automation; ``single=False``
    accepts a list of handler entries. Restricted to real functions: ESPHome's
    ``MockObjClass`` auto-generates any attribute (``__code__`` etc.) on access,
    so reading the closure off a non-function would explode rather than miss.
    """
    if not inspect.isfunction(validator):
        return None
    code = validator.__code__
    closure = validator.__closure__
    if closure is None or "single" not in code.co_freevars:
        return None
    value = closure[code.co_freevars.index("single")].cell_contents
    return value if isinstance(value, bool) else None


def _single_deep(validator: Any, depth: int = 0) -> bool | None:
    """``validate_automation`` ``single`` flag, descending ``vol.All`` / ``vol.Any``.

    Only descends real compound validators; ``MockObjClass`` values (cover's
    ``TRIGGERS`` maps ``on_*`` to mock C++ trigger classes) auto-generate a
    ``.validators`` attribute that would recurse forever.
    """
    if depth > 6:
        return None
    flag = _validate_automation_single(validator)
    if flag is not None:
        return flag
    if isinstance(validator, (vol.All, vol.Any)):
        for sub in validator.validators:
            flag = _single_deep(sub, depth + 1)
            if flag is not None:
                return flag
    return None


def _scan_schema_for_trigger_singles(
    node: Any,
    seen: set[int],
    out: dict[str, bool],
    depth: int = 0,
) -> None:
    """Walk a live schema for ``on_*`` automation triggers, recording ``single``."""
    if depth > 8:
        return
    candidate = _unwrap_schema_to_dict(node)
    if candidate is None or id(candidate) in seen:
        return
    seen.add(id(candidate))
    for key, val in candidate.items():
        key_name = key.schema if hasattr(key, "schema") else str(key)
        # ``_single_deep`` descends ``vol.All`` / ``vol.Any`` to the
        # ``validate_automation`` closure; a non-None result is itself proof the
        # ``on_*`` key is an automation (the ``single`` freevar is unique to it),
        # recovering wrapped triggers a schema-extract check misses (on_click).
        flag = _single_deep(val) if is_trigger_key(key_name) else None
        if flag is not None:
            out.setdefault(key_name, flag)
        else:
            _scan_schema_for_trigger_singles(val, seen, out, depth + 1)


def _import_trigger_module(top_key: str) -> Any:
    """Import the module owning *top_key*'s triggers (core config for device-level)."""
    name = (
        "esphome.core.config" if top_key in {"esphome", "core"} else f"esphome.components.{top_key}"
    )
    try:
        return importlib.import_module(name)
    except Exception:
        return None


@cache
def _live_trigger_singles(top_key: str) -> frozenset[tuple[str, bool]]:
    """``(on_key, single)`` pairs for *top_key*'s automation triggers, live from ESPHome.

    The schema bundle drops ``validate_automation``'s ``single`` flag, so recover
    it from the live validator closures. Best-effort: empty when the module isn't
    importable; a missing key falls through to the conservative non-list default.
    """
    from esphome.util import SimpleRegistry

    module = _import_trigger_module(top_key)
    if module is None:
        return frozenset()
    out: dict[str, bool] = {}
    seen: set[int] = set()
    # CONFIG_SCHEMA is often a ``vol.All`` (not a bare ``vol.Schema``), e.g.
    # core config's device-level on_boot/on_loop/on_shutdown live there;
    # ``_unwrap_schema_to_dict`` peels it.
    config_schema = getattr(module, "CONFIG_SCHEMA", None)
    if config_schema is not None:
        _scan_schema_for_trigger_singles(config_schema, seen, out)
    # One pass over module globals: schema-shaped globals carry component
    # triggers (``_<NAME>_SCHEMA``); a ``SimpleRegistry`` carries
    # registry-injected ones. Stay shallow (no submodule descent) to avoid
    # forcing lazy imports across the dependency graph on every top_key.
    registries: list[Any] = []
    for attr in dir(module):
        try:
            obj = getattr(module, attr)
        except Exception:  # noqa: S112 (best-effort module-global scan)
            continue
        if isinstance(obj, (vol.Schema, dict)):
            _scan_schema_for_trigger_singles(obj, seen, out)
        elif isinstance(obj, SimpleRegistry):
            registries.append(obj)
    # ``remote_receiver``'s per-protocol ``on_<proto>`` triggers live in
    # ``remote_base.TRIGGER_REGISTRY`` (a referenced submodule), not its own
    # schema; reach it directly rather than scanning every submodule.
    remote_base = getattr(module, "remote_base", None)
    reg = getattr(remote_base, "TRIGGER_REGISTRY", None) if remote_base is not None else None
    if isinstance(reg, SimpleRegistry):
        registries.append(reg)
    for registry in registries:
        _record_registry_singles(registry, out)
    return frozenset(out.items())


def _record_registry_singles(registry: Any, out: dict[str, bool]) -> None:
    """Record ``single`` for a registry's ``on_*`` entries (``(build_fn, validator)``)."""
    for key, value in registry.items():
        key_name = str(key)
        if not is_trigger_key(key_name):
            continue
        validator = value[-1] if isinstance(value, (tuple, list)) and value else value
        flag = _single_deep(validator)
        if flag is not None:
            out.setdefault(key_name, flag)


def _scan_schema_for_list_triggers(
    node: Any,
    seen: set[int],
    out: set[tuple[str, str]],
    depth: int = 0,
) -> None:
    """Walk a live schema for ``on_*`` triggers, recording their bare-list params."""
    if depth > 6:
        return
    candidate = _unwrap_schema_to_dict(node)
    if candidate is None or id(candidate) in seen:
        return
    seen.add(id(candidate))
    for key, val in candidate.items():
        key_name = key.schema if hasattr(key, "schema") else str(key)
        if is_trigger_key(key_name) and (schema := _automation_schema_dict(val)) is not None:
            for pkey, pval in schema.items():
                pname = pkey.schema if hasattr(pkey, "schema") else str(pkey)
                if pname not in _AUTOMATION_RESERVED_KEYS and _is_list_validator(pval):
                    out.add((key_name, pname))
        else:
            _scan_schema_for_list_triggers(val, seen, out, depth + 1)


# Automation-schema keys that are never user-typed params (the trigger's
# generated id and its action list).
_AUTOMATION_RESERVED_KEYS = frozenset({"trigger_id", "automation_id", "then"})


@cache
def _live_trigger_list_params(top_key: str) -> frozenset[tuple[str, str]]:
    """``(trigger_key, param_key)`` pairs for *top_key*'s bare-list trigger params.

    Recovered live from ESPHome because the schema bundle dumps a bare
    ``[item]`` validator (e.g. ``on_multi_click``'s ``timing``) as a
    scalar — see :func:`_is_list_validator`. Best-effort: empty when
    esphome or the component module isn't importable.
    """
    try:
        module = importlib.import_module(f"esphome.components.{top_key}")
    except Exception:
        return frozenset()
    out: set[tuple[str, str]] = set()
    seen: set[int] = set()
    for attr in dir(module):
        try:
            obj = getattr(module, attr)
        except Exception:  # noqa: S112 — best-effort module-global scan
            continue
        if isinstance(obj, (vol.Schema, dict)):
            _scan_schema_for_list_triggers(obj, seen, out)
    return frozenset(out)


def _extract_triggers_from_section(
    *,
    top_key: str,
    domain: str,
    section: dict,
    schema_dir: Path,
) -> list[dict]:
    """
    Scan a section's schemas for keys whose ``type == "trigger"``.

    Returns one entry per (schema_file, trigger_key) pair, with the
    trigger's own ``config_vars`` (e.g. ``on_click.min_length``)
    surfaced as :class:`ConfigEntry`-shaped params.
    """
    schemas = section.get("schemas") or {}
    out: list[dict] = []
    is_device_level = top_key == "esphome"
    # ``applies_to`` uses the canonical ``<base>.<stem>`` form so
    # it matches the YAML scoping set assembled in the controller
    # (``binary_sensor`` for bare triggers; ``cover.template`` for
    # template-cover-only triggers).
    applies_to = [] if is_device_level or domain == "core" else [domain]
    singles = dict(_live_trigger_singles(top_key))
    for schema_name, schema_body in schemas.items():
        if not isinstance(schema_body, dict):
            continue
        # ``*_ACTION_SCHEMA`` holds an action's nested response handlers
        # (homeassistant.action's on_success/on_error, http_request's
        # on_response) — configured under the action, not the component.
        # Emitting them as component triggers offers ``api: on_error:``,
        # which ESPHome rejects.
        if schema_name.endswith("_ACTION_SCHEMA"):
            continue
        inner = schema_body.get("schema") if isinstance(schema_body.get("schema"), dict) else None
        # A hub's CONFIG_SCHEMA inherits triggers via ``extends``
        # (``pn532_i2c`` ← ``pn532.PN532_SCHEMA``); scan it merged so the
        # trigger id carries the key the user actually configures. Not
        # platforms (base triggers already resolve via the bare domain),
        # not other schemas (only CONFIG_SCHEMA validates a top-level
        # block; merging ``fastled_base.BASE_SCHEMA`` emits unreachable ids).
        if inner is not None and schema_name == "CONFIG_SCHEMA" and "." not in top_key:
            cvs, _inherited = _merge_extends_config_vars(inner, schema_dir)
        else:
            cvs = (inner or {}).get("config_vars") or {}
        for key, value in cvs.items():
            # Action-fields (``set_action``, ``open_action``, ``*_mode``) are
            # ``type: trigger`` in the schema too, but the component performs
            # them on command — they're edited as component action-list fields,
            # not event triggers. Only ``on_*`` keys are real trigger hooks.
            if not is_trigger_key(key) or (raw := _trigger_field(value, schema_dir)) is None:
                continue
            docs = clean_docs(raw.get("docs"))
            param_entries, _accepts, _cond_gate = _extract_automation_param_schema(
                raw.get("schema") if isinstance(raw.get("schema"), dict) else None,
                schema_dir,
            )
            trigger_id = key if is_device_level else f"{top_key}.{key}"
            list_params = _live_trigger_list_params(top_key)
            single = singles.get(key)
            # A trigger's own params (on_time's cron fields,
            # on_value_range's bounds) are its primary config, not
            # advanced knobs the name-based heuristic would hide; surface
            # them on the main form like multi-sensor sub-readings (#983).
            for entry in param_entries:
                entry["advanced"] = False
                if (key, entry["key"]) in list_params:
                    entry["multi_value"] = True
            out.append(
                {
                    "id": trigger_id,
                    "name": _automation_label(domain, key, docs.name),
                    "description": docs.text,
                    "docs_url": docs.url or _CORE_AUTOMATION_DOCS,
                    "applies_to": applies_to,
                    "is_device_level": is_device_level,
                    # ESPHome single=False -> a YAML list of handlers is valid.
                    # Conservative: True only when introspection confirms it.
                    "supports_list": single is False,
                    "config_entries": [_strip_entry_defaults(e) for e in param_entries],
                }
            )
    return out


def _guard_automations(automations: dict[str, list[dict]], *, allow_dropped_triggers: bool) -> None:
    """Abort before the automations emit on an unhandled shape or a dropped live trigger."""
    _fail_on_unhandled_schema_shapes()
    if not allow_dropped_triggers:
        _fail_on_vanished_live_triggers(automations["triggers"])


def _fail_on_vanished_live_triggers(triggers: list[dict]) -> None:
    """Abort when a committed trigger the installed esphome still accepts was not emitted."""
    emitted = {trigger["id"] for trigger in triggers}
    vanished = []
    for trigger in _committed_artifact_rows(_AUTOMATIONS_INDEX_FILE, "triggers"):
        trigger_id = trigger.get("id")
        if not isinstance(trigger_id, str) or trigger_id in emitted:
            continue
        top_key, _, key = trigger_id.rpartition(".")
        if any(live == key for live, _single in _live_trigger_singles(top_key or "esphome")):
            vanished.append(trigger_id)
    if vanished:
        rows = "\n".join(f"  {trigger_id}" for trigger_id in sorted(vanished))
        raise SystemExit(
            "committed triggers the installed esphome still accepts were not emitted:\n"
            f"{rows}\n"
            "Teach _extract_triggers_from_section the new schema shape, or rerun with "
            "--allow-dropped-triggers if the drop is deliberate."
        )


def _trigger_field(raw: Any, schema_dir: Path) -> dict | None:
    """
    Return *raw* as a ``type: trigger`` field, peeling an extends-only wrapper.

    A wrapper (``sun``'s ``on_sunrise`` extending
    ``sun.ELEVATION_AUTOMATIONS_SCHEMA``) yields its trigger base with the
    wrapper's own docs; ``None`` when *raw* is no trigger.
    """
    if not isinstance(raw, dict):
        return None
    if raw.get("type") == "trigger":
        return raw
    inner = raw.get("schema")
    if raw.get("type") != "schema" or not isinstance(inner, dict) or inner.get("config_vars"):
        return None
    refs = inner.get("extends") or []
    if len(refs) != 1:
        return None
    base = _lookup_schema_ref(refs[0], schema_dir)
    if base is None or base.get("type") != "trigger":
        return None
    return {**base, "docs": raw.get("docs") or base.get("docs")}


def _extract_automation_param_schema(
    schema: dict | None,
    schema_dir: Path,
) -> tuple[list[dict], list[str], list[str]]:
    """
    Convert a parameter ``schema`` to ``(config_entries, accepts_action_list, condition_gate_keys)``.

    Action-list keys and condition-gate keys are stripped from
    ``config_entries`` so the editor renders them as recursive sub-trees
    instead of plain form fields; the gate keys come back ordered
    ``condition`` first.
    """
    if not schema:
        return [], [], []
    raw_entries = _convert_config_vars(schema, schema_dir)
    accepts_action_list: list[str] = []
    condition_gate_keys: list[str] = []
    # ``_convert_config_vars`` skips ``on_*`` triggers and keeps ``then`` /
    # ``else`` as plain fields; walk the merged config_vars (``extends``
    # resolved, so ``http_request.get`` sees its inherited triggers) to
    # collect every trigger / action-registry key into ``accepts_action_list``,
    # stripping any that did reach the form entries.
    stripped: set[str] = set()
    for key, raw in _merge_extends_config_vars(schema, schema_dir)[0].items():
        if not isinstance(raw, dict):
            continue
        if _drop_opaque_key("", key, raw):
            continue
        if _is_action_list_var(raw):
            accepts_action_list.append(key)
            stripped.add(key)
        elif key in _CONDITION_GATE_KEYS:
            # ``condition`` / ``all`` / ``any`` are boolean gates, never
            # user-typed values; strip by name since the schema tags them
            # inconsistently (``registry: condition`` or just a ``docs`` string).
            condition_gate_keys.append(key)
            stripped.add(key)
    config_entries = [e for e in raw_entries if e.get("key") not in stripped]
    condition_gate_keys.sort(key=lambda k: (k != "condition", k))
    return config_entries, accepts_action_list, condition_gate_keys


def _automation_label(domain: str, name: str, docs_name: str | None) -> str:
    """
    Pretty-print an automation registry entry's human-facing name.

    Precedence: core label table → ``"Domain → Name"`` for
    component-scoped entries → titlecased *name* for device-level
    and core. The ``docs_name`` ("See also" link target) is ignored
    because it's the docs page title, not the entry name.
    """
    del docs_name
    if domain == "core" and name in _CORE_AUTOMATION_LABELS:
        return _CORE_AUTOMATION_LABELS[name]
    pretty_name = name.replace("_", " ").replace(".", " ").title()
    # Device-level triggers (esphome.on_boot / on_loop / on_shutdown)
    # render bare — they're not scoped to a configured component.
    if domain in ("core", "esphome") or not domain:
        return pretty_name
    domain_label = domain.replace("_", " ").title()
    return f"{domain_label}{_AUTOMATION_LABEL_SEPARATOR}{pretty_name}"


def _drop_platform_trigger_twins(triggers: list[dict]) -> list[dict]:
    """Drop platform-scoped triggers that only restate a domain-level trigger of the same key."""
    # A driver schema re-lists its base's hooks (``xpt2046.touchscreen``
    # carries ``on_touch``); the bare-domain entry already applies to
    # every platform and carries the docs, so the twin only shadows it.
    domain_level: dict[tuple[str, str], dict] = {}
    for t in triggers:
        if len(t["applies_to"]) != 1 or "." in t["applies_to"][0]:
            continue
        slot = (t["applies_to"][0], bare_trigger_key(t["id"]))
        if slot in domain_level:
            msg = f"{domain_level[slot]['id']} and {t['id']} both host {slot[1]} on {slot[0]}"
            raise RuntimeError(msg)
        domain_level[slot] = t

    def is_twin(trigger: dict) -> bool:
        if len(trigger["applies_to"]) != 1 or "." not in trigger["applies_to"][0]:
            return False
        domain = trigger["applies_to"][0].split(".", 1)[0]
        twin = domain_level.get((domain, bare_trigger_key(trigger["id"])))
        return (
            twin is not None
            and not trigger["description"]
            and trigger["docs_url"] == _CORE_AUTOMATION_DOCS
            and trigger["config_entries"] == twin["config_entries"]
            and trigger["supports_list"] == twin["supports_list"]
        )

    return [t for t in triggers if not is_twin(t)]


def _link_undocumented_triggers(triggers: list[dict], component_docs: Mapping[str, str]) -> None:
    """Point each trigger with no docs of its own at its component's docs page, in place."""
    for trigger in triggers:
        if (
            trigger["description"]
            or trigger["docs_url"] != _CORE_AUTOMATION_DOCS
            or len(trigger["applies_to"]) != 1
        ):
            continue
        if url := component_docs.get(trigger["applies_to"][0]):
            trigger["docs_url"] = url


def _dedupe_by_id(entries: list[dict]) -> list[dict]:
    """
    Drop duplicate ids; keep the first occurrence; sort by id.

    The same id can land twice when a registry entry surfaces
    through both an ``action`` map and a shared ``schemas`` block.
    Sorting keeps the on-disk JSON diff stable across syncs.
    """
    seen: set[str] = set()
    out: list[dict] = []
    for entry in entries:
        eid = entry.get("id")
        if eid in seen:
            continue
        seen.add(eid)
        out.append(entry)
    return sorted(out, key=lambda e: e["id"])


if __name__ == "__main__":
    sys.exit(main())

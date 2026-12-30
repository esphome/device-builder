"""Constants for the ESPHome Device Builder."""

from __future__ import annotations

import os
import re
from enum import StrEnum
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import NamedTuple

from .helpers.cross_os_path import cross_os_basename


def _resolve_version() -> str:
    """
    Read the installed package version from wheel metadata.

    Real builds get the version stamped into ``pyproject.toml`` by the
    release workflow, which propagates to the installed distribution
    metadata. Source checkouts without an editable install fall back
    to ``0.0.0`` so imports keep working.
    """
    try:
        return version("esphome-device-builder")
    except PackageNotFoundError:
        return "0.0.0"


__version__ = _resolve_version()

DEFAULT_PORT = 6052
DEFAULT_HOST = "0.0.0.0"

# Shared credentials file in the config dir. It's not a buildable device
# config (no build dir / build_info.json) and is kept out of version
# history, so callers special-case it via ``is_secrets_file``.
SECRETS_FILENAME = "secrets.yaml"  # the file this project creates and writes
# Both spellings esphome accepts, for guards; pinned against esphome.const in tests.
SECRETS_FILENAMES: tuple[str, ...] = (SECRETS_FILENAME, "secrets.yml")
# Names the file esphome reads in place of a device's own ``secrets.yaml``.
SECRETS_FILE_ENV = "ESPHOME_SECRETS_FILE"
# A ``!secret <name>`` reference, the name bare or quoted, alone or in a flow collection.
# No leading assertion: a literal prefix keeps the scan on the regex engine's fast path.
SECRET_REF_RE = re.compile(
    r"""!secret\s+(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s"',}\]#]+))"""
)


def secret_ref_name(match: re.Match[str]) -> str:
    """Return the name a ``SECRET_REF_RE`` match references."""
    return match[match.lastgroup or "bare"]


def secret_ref_names(text: str) -> list[str]:
    """Names of every ``!secret`` reference in *text*, minus quoted literals and comment lines."""
    names: list[str] = []
    for match in SECRET_REF_RE.finditer(text):
        start = match.start()
        if start and (text[start - 1].isalnum() or text[start - 1] in "_\"'"):
            continue
        if text[text.rfind("\n", 0, start) + 1 : start].lstrip()[:1] == "#":
            continue
        names.append(secret_ref_name(match))
    return names


def secrets_file_override() -> Path | None:
    """
    Return the file ``$ESPHOME_SECRETS_FILE`` names, or ``None`` when it is unset.

    When set, it replaces each device's ``secrets.yaml``; a relative path is taken from the cwd.
    """
    value = os.environ.get(SECRETS_FILE_ENV)
    return Path(value).absolute() if value else None


def is_secrets_file(configuration: str | Path) -> bool:
    """
    Return True when *configuration* names a secrets file (``secrets.yaml`` or ``.yml``).

    An absolute path naming ``$ESPHOME_SECRETS_FILE`` is one too, whatever its name.
    """
    if _config_basename(configuration) in SECRETS_FILENAMES:
        return True
    path = os.fspath(configuration)
    return (
        (override := secrets_file_override()) is not None
        and Path(path).is_absolute()
        and _same_path(path, override)
    )


def _same_path(path: str, other: Path) -> bool:
    """Whether absolute *path* and *other* are lexically the same file."""
    return os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(other))  # noqa: PTH100


def _config_basename(configuration: str | Path) -> str:
    """Return the basename the way Win32 resolves it: case folded, trailing dots and spaces gone."""
    return cross_os_basename(str(configuration)).rstrip(". ").casefold()


# Trusted TCP site for HA Ingress. Bound only when ``--ha-addon`` is set,
# and bypasses the password gate (the supervisor has already authenticated
# the request).
DEFAULT_INGRESS_PORT = 8099

# Gateway of the HA Supervisor's hassio docker bridge. Mirrors the supervisor's
# own hardcoded constant (``DOCKER_IPV4_NETWORK_MASK[1]`` of ``172.30.32.0/23``):
# for a host-network add-on the supervisor computes the ingress target from that
# constant, not the live network, so it always connects here — binding this
# address is matching the supervisor by construction, not assuming a docker
# default. If HA ever changes it, both move in lockstep.
HA_SUPERVISOR_NETWORK_GATEWAY = "172.30.32.1"

# The supervisor's own address on the hassio bridge
# (``DOCKER_IPV4_NETWORK_MASK[2]``). The ingress proxy connects from here, so
# it's the source IP the trusted ingress site sees for the browser-UI path.
HA_SUPERVISOR_IP = "172.30.32.2"

# Default bind targets for the trusted HA Ingress site: loopback plus the
# supervisor gateway only — NEVER all interfaces. On a host-network add-on
# (the ESPHome add-on runs host-network for mDNS) ``0.0.0.0`` would put the
# no-auth ingress site on the LAN. Loopback serves HA core's host-network
# ESPHome integration (it connects to ``127.0.0.1:<ingress_port>``); the
# gateway serves the supervisor's ingress proxy. An explicit ``--ingress-host``
# overrides this default.
HA_INGRESS_DEFAULT_BIND_HOSTS = ("127.0.0.1", HA_SUPERVISOR_NETWORK_GATEWAY)

# Receiver-side TCP listener for the remote-build feature (issue #106).
# Different port from the dashboard's own HTTP listener so a
# misconfigured offloader can't accidentally hit the dashboard auth
# surface, and so paired peers can resolve "the remote-build URL"
# off the mDNS SRV record without ambiguity.
#
# The bind serves a Noise XX WebSocket at ``/remote-build/peer-link``
# over plain TCP — Noise provides confidentiality + mutual auth +
# forward secrecy at the application layer, so there's no SSLContext
# to manage.
DEFAULT_REMOTE_BUILD_PORT = 6055

# Candidate ports probed when the configured peer-link port is taken —
# multiple dashboard instances (e.g. the stable/beta/dev add-on flavors)
# can share one host-network host, and only one can hold each port.
REMOTE_BUILD_PORT_SCAN_ATTEMPTS = 10


# Long-form pin keys describing a board GPIO. Any other key in a pin mapping
# names an I/O-expander provider whose value is the hub id (or an
# ``{address: ...}`` hub selector). ``id`` is included because expander pin
# schemas share this base, so a channel carrying an ``id`` must not have it
# taken for the provider key.
BOARD_PIN_KEYS: frozenset[str] = frozenset(
    {
        "id",
        "number",
        "mode",
        "inverted",
        "allow_other_uses",
        "ignore_strapping_warning",
        "ignore_pin_validation_error",
        "drive_strength",
    }
)

# A board manifest's ``source.type`` written by the devices.esphome.io importer.
# Such boards are complete onboard configs; hand-curated manifests have no
# ``source`` block. Shared so the importer (writer) and the loader (reader)
# can't drift.
DEVICE_IMPORT_SOURCE_TYPE = "esphome-devices"

# ``source.type`` written by the esphome/bluetooth-proxies importer
# (script/sync_bluetooth_proxies.py).
BLUETOOTH_PROXY_IMPORT_SOURCE_TYPE = "bluetooth-proxies"

# Every ``source.type`` an importer owns. Membership means "imported board":
# the loader derives ``full_config`` from it, while each importer only
# overwrites / prunes manifests carrying its own type.
IMPORT_SOURCE_TYPES: frozenset[str] = frozenset(
    {DEVICE_IMPORT_SOURCE_TYPE, BLUETOOTH_PROXY_IMPORT_SOURCE_TYPE}
)

# Generated catalog categories for ESPHome's buses (the ``_CATEGORY_OVERRIDES``
# bus entries in script/sync_components.py). Mapping-style buses (i2c/spi/uart/
# modbus) collapse to ``"bus"``; platform-style buses (one_wire/canbus) keep
# their domain name as the category because they are ``IS_PLATFORM_COMPONENT``
# and have no top-level component, so the dep name itself equals the category.
# Shared so the importer (script/sync_esphome_devices.py, which lifts buses) and
# the validator (script/validate_definitions.py, which checks they were lifted)
# can't drift. Stdlib-only home, so neither script pulls in ``esphome``.
BUS_CATEGORIES: frozenset[str] = frozenset({"bus", "one_wire", "canbus"})

# Catalog categories that never appear as featured components — they belong in
# the dedicated "Add core configuration" dialog, not board recommendations.
# Shared by the importer (which must not lift such a component as a dependency
# hub) and the validator (which rejects manifests featuring one). ``time`` is
# deliberately absent: a page's ``time:`` platform is a hard dependency of
# leaves like ``sensor.total_daily_energy``, so imports must carry it.
FEATURED_EXCLUDED_CATEGORIES: frozenset[str] = frozenset({"core", "ota", "update"})

# esphome ``Toolchain`` values, as the plain strings a StorageJSON sidecar
# stores. Matched as strings rather than through ``esphome.const.Toolchain``
# to keep this module a stdlib-only leaf; the wire values don't change.
# Shared because the dashboard's spawn gate (``controllers/devices/
# backtrace.py``), the helper child's idedata decision (``helper_cli.py``) and
# the offload pack / unpack pair (``controllers/remote_build/
# artifacts_tarball.py``, ``helpers/remote_artifacts_materialise.py``) encode
# one contract and must agree; stdlib-only home, so the child pays nothing to
# import it.
TOOLCHAIN_ESP_IDF = "esp-idf"
TOOLCHAIN_SDK_NRF = "sdk-nrf"
TOOLCHAIN_ARDUINO = "arduino"


class ToolchainArtifacts(NamedTuple):
    """The build metadata a toolchain writes beside its firmware."""

    idedata_suffix: str
    idedata: bool
    platformio_ini: bool


_PLATFORMIO_ARTIFACTS = ToolchainArtifacts(".json", idedata=True, platformio_ini=True)
_TOOLCHAIN_ARTIFACTS = {
    TOOLCHAIN_ESP_IDF: ToolchainArtifacts(".json", idedata=False, platformio_ini=False),
    TOOLCHAIN_SDK_NRF: ToolchainArtifacts(".json", idedata=False, platformio_ini=False),
    TOOLCHAIN_ARDUINO: ToolchainArtifacts(".arduino.json", idedata=True, platformio_ini=False),
}
IDEDATA_SUFFIXES = frozenset(
    artifacts.idedata_suffix
    for artifacts in (_PLATFORMIO_ARTIFACTS, *_TOOLCHAIN_ARTIFACTS.values())
)


def toolchain_artifacts(toolchain: str | None) -> ToolchainArtifacts:
    """Return what the build for *toolchain* writes; PlatformIO for any other value."""
    if toolchain is None:
        return _PLATFORMIO_ARTIFACTS
    return _TOOLCHAIN_ARTIFACTS.get(toolchain, _PLATFORMIO_ARTIFACTS)


class DecodeUnavailable(StrEnum):
    """Why ``devices/decode_backtrace`` produced no frames.

    A closed vocabulary on the wire, minted by both the dashboard and the
    helper child and branched on by the frontend, so it lives in one place
    rather than as literals in each. The host validates the child's reply
    against it and maps anything else to ``HELPER_FAILED``, the same way a
    malformed ``decoded`` is treated: a drift between the two is a broken
    contract, not a new reason the client can act on.
    """

    NO_BACKTRACE = "no_backtrace"
    NO_BUILD = "no_build"
    # The ELF is here but the build tree it was compiled in is not, so nothing
    # local can resolve addr2line.
    ELF_ONLY = "elf_only"
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    DECODE_FAILED = "decode_failed"
    HELPER_FAILED = "helper_failed"

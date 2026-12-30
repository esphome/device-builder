"""Apply an HA-provisioned API encryption key to a device's YAML."""

from __future__ import annotations

import base64
import logging
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from esphome.const import __version__ as _installed_esphome_version

from ...helpers.api import CommandError
from ...helpers.async_ import run_in_executor
from ...helpers.device_config import read_device_config_async
from ...helpers.device_yaml import (
    UnreadableDependencyError,
    config_has_top_level_block,
    source_fingerprint,
    yaml_has_top_level_block,
)
from ...helpers.mac_addresses import normalize_mac
from ...helpers.yaml import (
    API_ENCRYPTION_KEY_PATH,
    OldKeyOutcome,
    YamlUpsertNotSupportedError,
    api_key_settled,
    component_block_present,
    is_indirected_scalar,
    read_yaml_scalar,
    rotate_api_encryption_key,
)
from ...models import ErrorCode
from .encryption_key_lookup import get_resolved_api_and_ota_keys
from .helpers import persist_if_unchanged, require_unchanged
from .resolve import resolve_config_subprocess
from .write_locks import yaml_lock_key

if TYPE_CHECKING:
    from ...models import Device
    from ..config.settings import DashboardSettings
    from .controller import DevicesController

_LOGGER = logging.getLogger(__name__)

_KEY_BYTES = 32
_KEPT_SUFFIX = "; the key was kept for a later attempt"


class KeyHandoffResult(StrEnum):
    """Wire ``result`` values for the HA encryption-key handoff."""

    STORED = "stored"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    NOT_WRITABLE = "not_writable"


async def set_encryption_key(
    controller: DevicesController, *, name: str, key: str, mac: str = ""
) -> dict[str, Any]:
    """Land an HA-provisioned key: splice into configured YAML(s) or stash for adoption."""
    _validate_key(key)
    normalized_mac = normalize_mac(mac)
    devices = _match_devices(controller, name, normalized_mac)
    if not devices:
        controller._pending_keys.set(name, key, normalized_mac)
        _LOGGER.info("Stored pending API encryption key for unadopted device %s", name)
        return {"result": KeyHandoffResult.STORED}

    outcomes, reason = await _apply_to_devices(controller, devices, key)
    if outcomes & {KeyHandoffResult.UPDATED, KeyHandoffResult.UNCHANGED}:
        # Consume the pending entry only once the key actually landed. Unconditional
        # on purpose: the device is configured now, so an older entry is stale cruft
        # to clear, which pop_if would keep; adoption is the side that must not drop
        # a push that overtook the key it spliced.
        controller._pending_keys.pop(name)
        reason = reason.removesuffix(_KEPT_SUFFIX)
    else:
        # Nothing accepted the key — keep a copy so a later push, the
        # post-install retry, or a delete-and-readopt can consume it.
        controller._pending_keys.set(name, key, normalized_mac)

    response: dict[str, Any] = {"configurations": [d.configuration for d in devices]}
    if KeyHandoffResult.UPDATED in outcomes:
        response["result"] = KeyHandoffResult.UPDATED
    elif KeyHandoffResult.UNCHANGED in outcomes:
        response["result"] = KeyHandoffResult.UNCHANGED
    else:
        response["result"] = KeyHandoffResult.NOT_WRITABLE
    # A duplicate-name sibling that refused must not vanish behind the
    # aggregate success — its YAML still carries a competing key.
    if KeyHandoffResult.NOT_WRITABLE in outcomes:
        _LOGGER.info("HA key handoff for %s refused: %s", name, reason)
    if reason:
        response["reason"] = reason
    return response


async def _apply_to_devices(
    controller: DevicesController, devices: list[Device], key: str
) -> tuple[set[KeyHandoffResult], str]:
    """Splice *key* into every device; returns the outcomes and the first refusal, else advisory."""
    outcomes: set[KeyHandoffResult] = set()
    refusal = advisory = ""
    for device in devices:
        try:
            outcome, why = await _apply_to_device(controller, device, key)
        except CommandError as err:
            # A failing sibling (validation rejection, vanished file)
            # must not unwind the loop: the key-retention policy and
            # the other devices' outcomes still apply.
            outcome, why = KeyHandoffResult.NOT_WRITABLE, err.message
            if err.code is ErrorCode.PRECONDITION_FAILED:
                # The first line only: the diff excerpt is for a caller that can retry.
                why = f"{why.partition('\n')[0]}{_KEPT_SUFFIX}"
        outcomes.add(outcome)
        if outcome is KeyHandoffResult.NOT_WRITABLE:
            refusal = refusal or why
        else:
            advisory = advisory or why
    return outcomes, refusal or advisory


def _match_devices(controller: DevicesController, name: str, mac: str) -> list[Device]:
    """Match by name, disambiguating duplicates (and misses) by MAC; none while adopting."""
    if name in controller.state.adopting:
        return []
    devices = controller._scanner.get_by_name(name)
    if mac and len(devices) > 1:
        by_mac = [d for d in devices if d.mac_address == mac]
        if by_mac:
            return by_mac
    if not devices and mac:
        return [d for d in controller.get_devices() if d.mac_address == mac]
    return devices


async def _apply_to_device(
    controller: DevicesController, device: Device, key: str
) -> tuple[KeyHandoffResult, str]:
    """Splice *key* into *device*'s YAML; returns ``(outcome, reason)``."""
    configuration = device.configuration
    content = await read_device_config_async(controller._db.settings, configuration)

    existing = read_yaml_scalar(content, API_ENCRYPTION_KEY_PATH)
    if existing is not None and is_indirected_scalar(existing):
        return await _settle_indirected_key(controller, configuration, key)
    if api_key_settled(content, key):
        return KeyHandoffResult.UNCHANGED, ""
    if existing is None and not device.api_enabled and not component_block_present(content, "api"):
        # The push itself proves the device's API is up (HA set the key
        # over it), but a package device that has never been compiled is
        # indistinguishable from a config the user stripped api: out of
        # — resolve the config and let ground truth decide. The scanner's own
        # in-process load is what cleared ``api_enabled``, so only the
        # subprocess adds information here.
        has_api = await _resolved_config_has_api(controller, configuration)
        if not has_api:
            reason = (
                "the resolved configuration does not enable the native API"
                if has_api is False
                else "the configuration could not be resolved to confirm the "
                f"native API{_KEPT_SUFFIX}"
            )
            return KeyHandoffResult.NOT_WRITABLE, reason

    keep_previous = _ota_old_key_supported()
    try:
        new_content, old_key_outcome = rotate_api_encryption_key(
            content,
            key,
            record_previous=keep_previous,
            replace_old_key=await _runs_yaml(controller, device, content),
        )
    except YamlUpsertNotSupportedError as exc:
        return KeyHandoffResult.NOT_WRITABLE, str(exc)
    if not api_key_settled(new_content, key):
        raise CommandError(
            ErrorCode.INTERNAL_ERROR, "Edited YAML doesn't round-trip through the reader"
        )

    verdict = await controller._validate_rewritten_yaml_or_raise(
        configuration, new_content, action="update encryption key", tolerate_unavailable=True
    )
    if verdict.unavailable:
        reason = (
            "the rewritten configuration could not be validated (the validator was "
            f"unavailable){_KEPT_SUFFIX}"
        )
        return KeyHandoffResult.NOT_WRITABLE, reason
    await persist_if_unchanged(
        controller,
        configuration,
        new_content,
        expected=content,
        message=f"Update API encryption key in {configuration}",
        require=partial(_require_unchanged_and_not_renamed, controller),
    )
    unrecorded = _unrecorded_reason(
        old_key_outcome,
        content,
        keep_previous=keep_previous,
        required=device.ota_encryption_required,
    )
    if unrecorded:
        _LOGGER.warning(
            "Replaced the api encryption key of %s without recording the previous one: %s",
            configuration,
            unrecorded,
        )
    return KeyHandoffResult.UPDATED, unrecorded


def _require_unchanged_and_not_renamed(
    controller: DevicesController, current: str, expected: str, configuration: str
) -> None:
    """Refuse a key for a device being renamed, as its new firmware is built without it."""
    staged = controller._get_staged_renames().values()
    if yaml_lock_key(configuration) in controller.state.renaming or configuration in staged:
        raise CommandError(ErrorCode.PRECONDITION_FAILED, f"{configuration} is being renamed")
    require_unchanged(current, expected, configuration)


def _ota_old_key_supported() -> bool:
    """Whether the installed esphome accepts ``ota: encryption: old_key:``."""
    from esphome import espota2  # noqa: PLC0415

    return hasattr(espota2, "CONF_OLD_KEY")


async def _runs_yaml(controller: DevicesController, device: Device, content: str) -> bool:
    """Whether the device reports the hash a storage regen produced for this very YAML *content*."""
    md = controller._metadata_store.get(device.configuration)
    deployed = device.runtime_state.deployed_config_hash
    if not (deployed and md.get("regen_config_hash") == deployed) or device.dependencies is None:
        return False
    try:
        current = await run_in_executor(
            source_fingerprint, controller._db.settings.config_dir, device.dependencies, content
        )
    except UnreadableDependencyError:
        return False
    return md.get("regen_content_fingerprint") == current


def _unrecorded_reason(
    outcome: OldKeyOutcome, content: str, *, keep_previous: bool, required: bool
) -> str:
    """Why the replaced api key did not land as ``old_key``; empty when it did or was not needed."""
    if outcome is OldKeyOutcome.KEPT_INDIRECTED:
        return (
            "old_key is provided via !secret or a substitution and was left as is; make sure "
            "it resolves to the key the device runs"
        )
    if outcome is OldKeyOutcome.KEPT_EXISTING:
        return (
            "an earlier old_key was kept because the device is not known to run the replaced "
            "key; if the next OTA install is refused, set old_key to the key the device runs"
        )
    # A block missing from the file only matters when the resolved config requires encryption.
    if outcome is OldKeyOutcome.NO_ENCRYPTION_BLOCK and not required:
        return ""
    if outcome is OldKeyOutcome.NOT_RECORDED or (
        outcome is OldKeyOutcome.NO_ENCRYPTION_BLOCK and not keep_previous
    ):
        return (
            f"esphome {_installed_esphome_version} predates ota encryption old_key; the next "
            "OTA install needs esphome 2026.11 or newer, or a serial flash"
        )
    if outcome is OldKeyOutcome.NO_ENCRYPTION_BLOCK:
        where = (
            "in this file has no encryption: block the line-based rewrite can edit (it comes "
            "from a package or include, or has an unsupported shape)"
            if yaml_has_top_level_block(content, "ota")
            else "is not in this file (packages or !include)"
        )
        return (
            f"the OTA block {where}; add the previous key as old_key where it lives, or the next "
            "install needs a serial flash"
        )
    return ""


async def _resolved_config_has_api(
    controller: DevicesController, configuration: str
) -> bool | None:
    """Whether ``esphome config`` sees ``api:``; a no-api verdict is kept per file identity."""
    path, identity = await run_in_executor(_locate_and_stat, controller._db.settings, configuration)
    memo = controller.state.apiless_resolves
    if identity is not None and memo.get(configuration) == identity:
        return False
    config = await resolve_config_subprocess(controller, path)
    if config is None:
        return None
    has_api = config_has_top_level_block(config, "api")
    if has_api or identity is None:
        memo.pop(configuration, None)
    else:
        memo[configuration] = identity
    return has_api


def _locate_and_stat(
    settings: DashboardSettings, configuration: str
) -> tuple[Path, tuple[int, int] | None]:
    """Resolve *configuration* and stat it in one hop; identity is ``None`` when the stat fails."""
    path = settings.rel_path(configuration)
    try:
        st = path.stat()
    except OSError:
        return path, None
    return path, (st.st_mtime_ns, st.st_size)


async def _settle_indirected_key(
    controller: DevicesController, configuration: str, key: str
) -> tuple[KeyHandoffResult, str]:
    """Never rewrite a ``!secret`` / ``${…}`` api key; UNCHANGED only when it resolves to *key*."""
    prefix = "the key is provided via !secret, !include, or a substitution"
    resolved, ota_resolved = await get_resolved_api_and_ota_keys(controller, configuration)
    if resolved == key:
        if ota_resolved and ota_resolved != key:
            reason = (
                f"{prefix} and already resolves to the pushed key, but the resolved "
                "OTA encryption key differs from it"
            )
            return KeyHandoffResult.NOT_WRITABLE, reason
        return KeyHandoffResult.UNCHANGED, ""
    if not resolved:
        return (
            KeyHandoffResult.NOT_WRITABLE,
            f"{prefix} that could not be resolved{_KEPT_SUFFIX}",
        )
    return KeyHandoffResult.NOT_WRITABLE, f"{prefix} and resolves to a different value"


def _validate_key(key: str) -> None:
    """Require a base64 literal decoding to exactly 32 bytes."""
    try:
        decoded = base64.b64decode(key, validate=True)
    except ValueError as exc:
        raise CommandError(ErrorCode.INVALID_ARGS, "key must be base64") from exc
    if len(decoded) != _KEY_BYTES:
        raise CommandError(ErrorCode.INVALID_ARGS, "key must decode to exactly 32 bytes")

"""Discovery / adoption helpers for the devices controller."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, NamedTuple

from esphome import const

from ...helpers.api import CommandError
from ...helpers.async_ import run_in_executor
from ...helpers.atomic_io import atomic_write_exclusive
from ...helpers.config_layout import refuse_nested_name_clash
from ...helpers.device_yaml import (
    configuration_filename,
    generate_adoption_yaml,
    get_ota_encryption_key,
    ota_encryption_block_unresolved,
)
from ...helpers.yaml import (
    API_ENCRYPTION_KEY_PATH,
    YamlUpsertNotSupportedError,
    api_key_settled,
    component_block_present,
    generate_api_encryption_key,
    read_yaml_scalar,
    upsert_api_encryption_key,
)
from ...models import (
    AdoptableDevice,
    ErrorCode,
    EventType,
    ImportableDeviceAddedData,
    ImportableDeviceRemovedData,
)
from ..editor import IMPORT_VALIDATE_TIMEOUT
from .import_full_config import (
    fetch_full_config,
    local_includes,
    materialize_full_config,
    package_fallback_warning,
)
from .mutations_yaml import PackageWarning, packages_block_span
from .resolve import resolve_config

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from .controller import DevicesController

_LOGGER = logging.getLogger(__name__)

_UNRESOLVED_WARNING = (
    "The package could not be resolved during adoption, so no API "
    "encryption key was added; edit and install the device to "
    "add one, or let Home Assistant provision it."
)
_OWN_OTA_KEY_WARNING = (
    "The package gives the OTA platform its own encryption key, so no API "
    "encryption key was generated; edit the device to use one key for both."
)
_STAYS_STORED = (
    "was not applied and stays stored; installing this config may cut Home Assistant off "
    "until it re-provisions."
)
_NOT_APPLIED_TAIL = f" The key Home Assistant provisioned {_STAYS_STORED}"
_LATE_PUSH_WARNING = (
    f"A key Home Assistant pushed while the config was being written {_STAYS_STORED}"
)


@dataclass(frozen=True, slots=True)
class _AdoptionKeyContext:
    """The adoption the key step works on: the validated unkeyed YAML and its shape."""

    controller: DevicesController
    name: str
    path: Path
    content: str
    verbatim: bool

    @property
    def insert_api(self) -> bool:
        """Whether a splice may add the ``api:`` block; never on verbatim upstream YAML."""
        return not self.verbatim

    def packages_span(self, text: str) -> tuple[int, int] | None:
        """Return the span of *text* whose errors count as package-confined, or none."""
        return None if self.verbatim else packages_block_span(text)


class _KeyOutcome(NamedTuple):
    """What the key step reports, plus the YAML still to write and the pending key to consume."""

    validation_warning: PackageWarning | None
    key_warning: str | None
    to_write: str | None = None
    consume: str | None = None


class _SplicedKey(NamedTuple):
    """A freshly keyed YAML, or why the shape refused the splice."""

    keyed: str | None
    refusal: str | None


async def import_device(
    controller: DevicesController,
    *,
    name: str,
    project_name: str,
    package_import_url: str,
    friendly_name: str | None,
    encryption: str | None,
) -> dict:
    """Import / adopt a discovered device."""
    configuration = f"{name}.yaml"
    # ``rel_path`` resolves symlinks (blocking) - executor.
    path = await run_in_executor(controller._db.settings.rel_path, configuration)
    # The adopt dialog always imports under the factory broadcast name
    # (frontend applies an edited name via the post-adopt rename flow),
    # so the name-keyed lookup is exact; an absent row falls through to
    # Wi-Fi.
    adoptable = controller.state.import_result.get(name)
    network = adoptable.network if adoptable and adoptable.network else const.CONF_WIFI
    async with _name_claimed(controller, name):
        # Peek, don't pop; a failed import must keep the key for retry.
        pending = controller._pending_keys.get(name)
        source = await _adoption_source(
            name,
            friendly_name,
            project_name,
            package_import_url,
            network_provided=network != const.CONF_WIFI,
            api_encryption_key=pending["key"] if pending else None,
        )
        content = source.content
        config_dir = controller._db.settings.config_dir
        await run_in_executor(refuse_nested_name_clash, config_dir, configuration)
        try:
            await run_in_executor(atomic_write_exclusive, path, content.encode("utf-8"))
        except FileExistsError as exc:
            msg = f"Configuration {configuration} already exists"
            raise CommandError(ErrorCode.INVALID_ARGS, msg) from exc

        async with _rolled_back_on_failure(path):
            ctx = _AdoptionKeyContext(controller, name, path, content, verbatim=source.verbatim)
            # Adopt tolerates a validator timeout on a short budget: the config's
            # ``github://`` fetch can outlast a full validate.
            verdict = await controller._validate_rewritten_yaml_or_raise(
                configuration,
                content,
                action="import",
                tolerate_unavailable=True,
                timeout=IMPORT_VALIDATE_TIMEOUT,
                packages_span=ctx.packages_span(content),
                failure_tail=". The import was rolled back; nothing was written.",
            )
            outcome = await _finalize_adoption_key(
                ctx, warning=verdict.warning, encryption=encryption
            )

    await controller._register_new_device(configuration, f"Import {configuration}")

    # The scan's ADDED handler retires the row and probes; a failed
    # scan would otherwise leave the adopt banner up until the next poll.
    controller._on_importable_removed(name)
    result = {"configuration": configuration}
    validation = outcome.validation_warning
    texts = (source.warning, validation.text if validation else None, outcome.key_warning)
    if warnings := [w for w in texts if w]:
        result["warning"] = "\n".join(warnings)
    return result


async def toggle_ignore(controller: DevicesController, *, name: str, ignore: bool) -> None:
    """Mark a discovered device as ignored / visible in the import list."""
    ignored = controller.state.ignored_devices
    if (name in ignored) is not ignore:
        if ignore:
            ignored.add(name)
        else:
            ignored.discard(name)
        controller._schedule_ignored_devices_save()
    # Mirror the new flag onto the cached AdoptableDevice and
    # re-publish ADDED so subscribed frontends update the badge
    # without waiting for a full re-discovery cycle.
    existing = controller.state.import_result.get(name)
    if existing is not None and existing.ignored != ignore:
        on_importable_added(controller, replace(existing, ignored=ignore))


def on_importable_added(controller: DevicesController, device: AdoptableDevice) -> None:
    """Stash a newly-discovered importable device and notify subscribers."""
    if configuration_filename(device.name) in controller._get_staged_renames():
        # A renamed device can announce its new name before the swap lists it.
        return
    controller.state.import_result[device.name] = device
    controller._db.bus.fire(
        EventType.IMPORTABLE_DEVICE_ADDED, ImportableDeviceAddedData(device=device)
    )


def on_importable_removed(controller: DevicesController, name: str) -> None:
    """Forget an importable device that disappeared from mDNS."""
    if controller.state.import_result.pop(name, None) is None:
        return
    controller._db.bus.fire(
        EventType.IMPORTABLE_DEVICE_REMOVED, ImportableDeviceRemovedData(name=name)
    )


def get_importable_devices(controller: DevicesController) -> list[AdoptableDevice]:
    """Snapshot of importable devices, filtered against the configured-name set."""
    configured_names = {d.name for d in controller._scanner.devices}
    return [d for d in controller.state.import_result.values() if d.name not in configured_names]


@asynccontextmanager
async def _name_claimed(controller: DevicesController, name: str) -> AsyncIterator[None]:
    """Hold *name* against the key handoff and a second adopt for the block, rollback included."""
    if name in controller.state.adopting:
        raise CommandError(ErrorCode.INVALID_ARGS, f"Configuration {name}.yaml is being adopted")
    controller.state.adopting.add(name)
    try:
        yield
    finally:
        controller.state.adopting.discard(name)


class _AdoptionSource(NamedTuple):
    """The YAML to write, whether it is the upstream text verbatim, and any fallback note."""

    content: str
    verbatim: bool
    warning: str | None = None


async def _adoption_source(
    name: str,
    friendly_name: str | None,
    project_name: str,
    package_import_url: str,
    *,
    network_provided: bool,
    api_encryption_key: str | None,
) -> _AdoptionSource:
    """Resolve the YAML an adoption writes: the pinned upstream copy or the package form."""
    package_url, _, query = package_import_url.partition("?")
    warning = None
    if "full_config" in query:
        fetched = await fetch_full_config(package_import_url)
        includes = local_includes(fetched)
        if not includes:
            content = materialize_full_config(fetched, name, friendly_name)
            return _AdoptionSource(content, verbatim=True)
        # A single-file copy can never satisfy its ``!include``s; the
        # package form resolves them inside the vendor's repository.
        warning = package_fallback_warning(includes)
    else:
        package_url = package_import_url
    content = generate_adoption_yaml(
        name,
        friendly_name,
        project_name,
        package_url,
        network_provided=network_provided,
        api_encryption_key=api_encryption_key,
    )
    return _AdoptionSource(content, verbatim=False, warning=warning)


@asynccontextmanager
async def _rolled_back_on_failure(path: Path) -> AsyncIterator[None]:
    """Discard *path* when the block fails; a file that stays behind is named in the error."""
    failure: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        failure = exc
        raise
    finally:
        if failure is not None and not await _try_discard(path) and isinstance(failure, Exception):
            _LOGGER.error(
                "Adoption of %s failed and its YAML could not be removed",
                path.stem,
                exc_info=failure,
            )
            raise CommandError(
                ErrorCode.INTERNAL_ERROR,
                f"Adoption failed: {failure}. The partially written {path.name} could "
                "not be removed; delete it before retrying.",
            ) from failure


async def _try_discard(path: Path) -> bool:
    """Remove *path* off the loop, shielded; ``False`` when the file may still be there."""
    try:
        await asyncio.shield(run_in_executor(_discard, path))
    except Exception:
        _LOGGER.exception("Rolling the adoption back did not complete; %s may remain", path.name)
        return False
    return True


def _discard(path: Path) -> None:
    """Remove the adoption YAML."""
    path.unlink(missing_ok=True)


async def _finalize_adoption_key(
    ctx: _AdoptionKeyContext, *, warning: PackageWarning | None, encryption: str | None
) -> _KeyOutcome:
    """Land the right API key after validation; owns the write and the pending-key consumption."""
    # Re-peek: a push can land during the validate window, after the generate-time peek.
    fresh = _pending_key(ctx)
    if fresh is not None:
        outcome = await _splice_pending_key_validated(ctx, fresh, warning)
    elif encryption and ctx.insert_api:
        outcome = await _mint_key_unless_package_encrypts(ctx, warning)
    else:
        outcome = _KeyOutcome(warning, None)
    return await _write_keyed(ctx, outcome, handled=fresh, warning=warning)


async def _write_keyed(
    ctx: _AdoptionKeyContext,
    outcome: _KeyOutcome,
    *,
    handled: str | None,
    warning: PackageWarning | None,
) -> _KeyOutcome:
    """Land a key pushed since *handled*, write the keyed YAML and consume the pending key in it."""
    pushed = _pending_key(ctx)
    if pushed is not None and pushed != handled:
        outcome = await _land_late_push(ctx, outcome, pushed, warning)
    if outcome.to_write is not None:
        await ctx.controller._write_yaml_atomic_async(ctx.path, outcome.to_write)
    if outcome.consume is not None:
        ctx.controller._pending_keys.pop_if(ctx.name, outcome.consume)
    if _pending_key(ctx) in (None, pushed):
        return outcome
    _LOGGER.warning("A key pushed for %s while its config was being written stays stored", ctx.name)
    return outcome._replace(
        key_warning=" ".join(filter(None, (outcome.key_warning, _LATE_PUSH_WARNING)))
    )


async def _land_late_push(
    ctx: _AdoptionKeyContext, outcome: _KeyOutcome, key: str, warning: PackageWarning | None
) -> _KeyOutcome:
    """Land *key*, pushed after the key step decided, esphome-checked; a refusal keeps *outcome*."""
    landed = await _splice_pending_key_validated(ctx, key, warning)
    if landed.key_warning is None:
        return landed
    return outcome._replace(
        key_warning=" ".join(filter(None, (outcome.key_warning, landed.key_warning)))
    )


def _pending_key(ctx: _AdoptionKeyContext) -> str | None:
    """Return the key Home Assistant has pending for this adoption, if any."""
    entry = ctx.controller._pending_keys.get(ctx.name)
    return None if entry is None else entry["key"]


async def _mint_key_unless_package_encrypts(
    ctx: _AdoptionKeyContext, warning: PackageWarning | None
) -> _KeyOutcome:
    """Bake a fresh API key unless the resolved package already enables encryption."""
    config, resolved = await resolve_config(ctx.controller, ctx.path, spawn=warning is None)
    api_block = config.get("api") if config else None
    # Presence check, not get_api_encryption_block: a bare ``encryption:``
    # can resolve to null and must still count as package-provided.
    if isinstance(api_block, dict) and "encryption" in api_block:
        return _KeyOutcome(warning, None)
    # A package's own OTA key would have to match a baked api key; leave both out.
    if get_ota_encryption_key(config) or ota_encryption_block_unresolved(config):
        return _KeyOutcome(warning, _OWN_OTA_KEY_WARNING)
    tentative = config is not None and warning is not None and warning.only_missing_api_key
    if not resolved and not tentative:
        _LOGGER.warning("Could not resolve %s; adopted without a generated API key", ctx.path.name)
        return _KeyOutcome(warning, _UNRESOLVED_WARNING)
    return await _mint_key(ctx, warning, resolved=resolved)


async def _mint_key(
    ctx: _AdoptionKeyContext, warning: PackageWarning | None, *, resolved: bool
) -> _KeyOutcome:
    """Splice a fresh key and re-check when the unkeyed YAML warned; strict when unresolved."""
    splice = _splice_key(ctx.content, generate_api_encryption_key(), insert_api=ctx.insert_api)
    if splice.keyed is None:
        _LOGGER.warning(
            "Could not splice a key into %s (%s); adopted without one",
            ctx.path.name,
            splice.refusal,
        )
        return _KeyOutcome(
            warning,
            f"A generated API encryption key could not be spliced in ({splice.refusal}); "
            "adopted without one.",
        )
    if warning is None:
        return _KeyOutcome(None, None, to_write=splice.keyed)
    recheck = await _revalidate_keyed(
        ctx, splice.keyed, warning, failure_tail=". Adopted without a key."
    )
    if recheck.key_warning is not None:
        return recheck
    if not resolved and recheck.validation_warning is not None:
        _LOGGER.warning(
            "Could not resolve %s; a key did not repair it (%s), adopted without one",
            ctx.path.name,
            recheck.validation_warning.text,
        )
        return _KeyOutcome(warning, _UNRESOLVED_WARNING)
    return _KeyOutcome(recheck.validation_warning, None, to_write=splice.keyed)


async def _splice_pending_key_validated(
    ctx: _AdoptionKeyContext, key: str, warning: PackageWarning | None
) -> _KeyOutcome:
    """Splice the HA-provisioned *key* and let esphome check it; a refusal keeps the key pending."""
    if api_key_settled(ctx.content, key):
        return _KeyOutcome(warning, None, consume=key)
    splice = _splice_key(ctx.content, key, insert_api=ctx.insert_api)
    if splice.keyed is None:
        return _KeyOutcome(warning, f"{splice.refusal}{_NOT_APPLIED_TAIL}")
    # An OTA block the line walker can't read may still hold a key the splice
    # can't reconcile; esphome decides before anything is written.
    recheck = await _revalidate_keyed(
        ctx, splice.keyed, warning, failure_tail=f".{_NOT_APPLIED_TAIL}"
    )
    if recheck.key_warning is not None:
        return recheck
    return recheck._replace(to_write=splice.keyed, consume=key)


async def _revalidate_keyed(
    ctx: _AdoptionKeyContext, keyed: str, warning: PackageWarning | None, *, failure_tail: str
) -> _KeyOutcome:
    """Re-check a keyed YAML; an outage keeps *warning*, a refusal lands in ``key_warning``."""
    try:
        verdict = await ctx.controller._validate_rewritten_yaml_or_raise(
            ctx.path.name,
            keyed,
            action="import",
            tolerate_unavailable=True,
            timeout=IMPORT_VALIDATE_TIMEOUT,
            packages_span=ctx.packages_span(keyed),
            failure_tail=failure_tail,
        )
    except CommandError as err:
        return _KeyOutcome(warning, err.message)
    return _KeyOutcome(warning if verdict.unavailable else verdict.warning, None)


def _splice_key(content: str, key: str, *, insert_api: bool) -> _SplicedKey:
    """Splice *key* into *content*; a missing ``api:`` block is added only with *insert_api*."""
    if (
        not insert_api
        and read_yaml_scalar(content, API_ENCRYPTION_KEY_PATH) is None
        and not component_block_present(content, "api")
    ):
        return _SplicedKey(
            None,
            "The imported config does not declare an api: block, so there "
            "is nowhere to put the Home Assistant provisioned key.",
        )
    try:
        spliced = upsert_api_encryption_key(content, key)
    except YamlUpsertNotSupportedError as exc:
        return _SplicedKey(None, str(exc))
    if spliced == content:
        return _SplicedKey(
            None,
            "The imported config supplies its own API encryption key via !secret, !include, or a "
            "substitution.",
        )
    if not api_key_settled(spliced, key):
        return _SplicedKey(None, "The imported config's shape defeated the key splice.")
    return _SplicedKey(spliced, None)

"""Bundle-import staging for the ``POST /api/devices/import_bundle`` route.

Lands an ``esphome bundle`` archive (``.esphomebundle.tar.gz``) as a
device: the main YAML plus its ``!include``s, local external components,
and a merged ``secrets.yaml``. Two-phase by design: the first call
reports any on-disk files the bundle would overwrite so the user picks
which to replace, then re-uploads with ``overwrite`` set.
"""

from __future__ import annotations

import logging
import shutil
import tempfile
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from esphome.core import EsphomeError

from ...constants import SECRETS_FILENAME, is_secrets_file
from ...helpers.api import CommandError
from ...helpers.async_ import run_in_executor
from ...helpers.bundle_limits import BUNDLE_MAX_TOTAL_BYTES
from ...helpers.config_layout import config_secrets_path, refuse_nested_name_clash
from ...helpers.device_yaml import configuration_stem, parse_platform_from_yaml
from ...helpers.secrets_state import merge_secrets_file
from ...helpers.uncancellable import run_to_completion
from ...helpers.yaml import ESPHOME_FRIENDLY_NAME_PATH, read_yaml_scalar, write_user_yaml
from ...models import ErrorCode, ImportBundleResponse
from .helpers import _validate_archive_configuration
from .mutations_create import init_device_storage
from .write_locks import yaml_write_locks

if TYPE_CHECKING:
    from .controller import DevicesController

_LOGGER = logging.getLogger(__name__)


async def import_bundle(
    controller: DevicesController,
    *,
    bundle_bytes: bytes | bytearray,
    overwrite: list[str] | None = None,
) -> ImportBundleResponse:
    """
    Import an ``esphome bundle`` archive as a device.

    Returns ``status="conflicts"`` (nothing written) when bundle files
    already exist and *overwrite* is ``None``; the caller re-uploads the
    same bytes with the chosen paths in *overwrite*. ``secrets.yaml`` is
    always merged, never reported as a conflict. On ``status="imported"``
    the response carries ``written`` (files placed) and ``kept`` (existing
    files the caller left untouched), so a partial import is never masked
    as a full one.
    """
    _validate_raw_bundle(bundle_bytes)
    # One protected task from temp-dir creation to cleanup, so a cancel strands neither.
    outcome = await run_to_completion(
        _import(controller, bundle_bytes, overwrite), name="import bundle"
    )
    if outcome.conflicts is not None:
        return ImportBundleResponse(
            status="conflicts",
            configuration=outcome.configuration,
            conflicts=outcome.conflicts,
            has_secrets=outcome.has_secrets,
            esphome_version=outcome.esphome_version,
        )
    return ImportBundleResponse(
        status="imported",
        configuration=outcome.configuration,
        conflicts=[],
        written=outcome.written,
        kept=outcome.kept,
        has_secrets=outcome.has_secrets,
        esphome_version=outcome.esphome_version,
    )


@dataclass
class _Plan:
    """The extracted bundle: its manifest fields and the files it would place."""

    configuration: str
    has_secrets: bool
    esphome_version: str
    placements: list[tuple[str, Path]]


@dataclass
class _Outcome:
    """Result of the executor-side placement step.

    ``conflicts is None`` means the tree was placed; a list (possibly
    empty only on the resolved second pass) means nothing was written.
    """

    configuration: str
    conflicts: list[str] | None
    has_secrets: bool
    esphome_version: str
    # True when the main config already existed (overwrite of a live
    # device); its metadata + StorageJSON are then preserved.
    main_existed: bool = False
    # Files placed (created or overwritten) and existing files left
    # untouched on the resolved pass. ``kept`` is non-empty exactly when
    # the import was partial, so the response can say so honestly.
    written: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)


async def _import(
    controller: DevicesController,
    bundle_bytes: bytes | bytearray,
    overwrite: list[str] | None,
) -> _Outcome:
    """Extract into a temp dir, then place the files under their write locks; one at a time."""
    config_dir = controller._db.settings.config_dir
    lock = controller._bundle_import_lock
    # Refused, not queued: a waiting upload would pin its whole buffer. The check and
    # the acquire below run without a suspension in between, so they can't race.
    if lock.locked():
        msg = "Another bundle import is running; upload again when it finishes"
        raise CommandError(ErrorCode.UNAVAILABLE, msg)
    async with lock:
        tmp_path = Path(await run_in_executor(partial(tempfile.mkdtemp, prefix="esphb-import-")))
        try:
            plan = await run_in_executor(_plan_bundle, bundle_bytes, tmp_path)
            # The write lock of every destination but the secrets files (they answer to
            # the secrets lock), held across the placement and the history commit so a
            # guarded save of any of them can't interleave with either. Taken before the
            # secrets lock, the order every other writer uses.
            destinations = [
                plan.configuration,
                *(rel for rel, _ in plan.placements if not is_secrets_file(rel)),
            ]
            async with yaml_write_locks(controller, destinations):
                # Placement writes the bundle's files (secrets, !include fragments, packages,
                # external_components). Funnel through the shared lock + editor-cache drop so
                # any of those overwrites refreshes an open editor's lint, not just secrets.
                outcome = await controller._db.write_secrets_locked(
                    _place_bundle, plan, config_dir, overwrite
                )
                if outcome.conflicts is None:
                    # The YAML is on disk; register it the same way create_device does.
                    # Overwriting a live device preserves its labels / comment / board_id.
                    await controller._register_new_device(
                        outcome.configuration,
                        f"Import bundle {outcome.configuration}",
                        clear_metadata=not outcome.main_existed,
                    )
                return outcome
        finally:
            await run_in_executor(_remove_staging, tmp_path)


def _remove_staging(tmp_path: Path) -> None:
    """Delete the staging tree, logging what it could not remove (blocking)."""
    shutil.rmtree(tmp_path, ignore_errors=True)
    if tmp_path.exists():
        _LOGGER.warning("Could not fully remove bundle staging dir %s", tmp_path)


def _plan_bundle(bundle_bytes: bytes | bytearray, tmp_path: Path) -> _Plan:
    """Extract the bundle under *tmp_path* and list the files it would place (blocking)."""
    # Lazy: keeps esphome.bundle off cold import.
    from esphome.bundle import (  # noqa: PLC0415
        MANIFEST_FILENAME,
        extract_bundle,
        read_bundle_manifest,
    )

    bundle_path = tmp_path / "upload.esphomebundle.tar.gz"
    bundle_path.write_bytes(bundle_bytes)
    try:
        manifest = read_bundle_manifest(bundle_path)
    except EsphomeError as exc:
        raise CommandError(ErrorCode.INVALID_ARGS, f"Not a valid ESPHome bundle: {exc}") from exc

    config_filename = manifest.config_filename
    _validate_archive_configuration(config_filename)
    if is_secrets_file(config_filename):
        msg = f"The bundle's main config can't be {config_filename}, the secrets file."
        raise CommandError(ErrorCode.INVALID_ARGS, msg)

    staging = tmp_path / "staging"
    try:
        extract_bundle(bundle_path, staging)
    except EsphomeError as exc:
        raise CommandError(ErrorCode.INVALID_ARGS, f"Couldn't extract bundle: {exc}") from exc

    # Refuse a non-text main config before anything is placed, so a
    # corrupt bundle is a clean error rather than a half-written tree
    # with a degraded sidecar.
    try:
        (staging / config_filename).read_text("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CommandError(
            ErrorCode.INVALID_ARGS,
            f"The bundle's main config {config_filename} isn't valid UTF-8 text.",
        ) from exc

    return _Plan(
        configuration=config_filename,
        has_secrets=manifest.has_secrets,
        esphome_version=manifest.esphome_version,
        placements=[
            (rel, src)
            for src in sorted(staging.rglob("*"))
            if src.is_file() and (rel := src.relative_to(staging).as_posix()) != MANIFEST_FILENAME
        ],
    )


def _place_bundle(plan: _Plan, config_dir: Path, overwrite: list[str] | None) -> _Outcome:
    """Report the conflicts, or place the planned files into *config_dir* (blocking)."""
    overwrite_set = set(overwrite or [])
    config_filename = plan.configuration
    refuse_nested_name_clash(config_dir, config_filename)
    main_existed = (config_dir / config_filename).exists()
    conflicts = sorted(
        rel for rel, _ in plan.placements if rel != SECRETS_FILENAME and (config_dir / rel).exists()
    )
    if conflicts and overwrite is None:
        return _Outcome(
            configuration=config_filename,
            conflicts=conflicts,
            has_secrets=plan.has_secrets,
            esphome_version=plan.esphome_version,
            main_existed=main_existed,
        )

    written: list[str] = []
    kept: list[str] = []
    for rel, src in plan.placements:
        if rel == SECRETS_FILENAME:
            merge_secrets_file(src, config_secrets_path(config_dir))
            continue
        dest = config_dir / rel
        # A conflicting file the user didn't pick is left as-is; record
        # it so the caller can tell a partial import from a full one.
        if dest.exists() and rel not in overwrite_set:
            kept.append(rel)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        write_user_yaml(dest, src.read_bytes())
        written.append(rel)

    # A new device gets a fresh sidecar; overwriting a live one keeps
    # its existing StorageJSON (build state) and dashboard metadata.
    if not main_existed:
        _init_bundle_storage(config_dir, config_filename)
    return _Outcome(
        configuration=config_filename,
        conflicts=None,
        written=sorted(written),
        kept=sorted(kept),
        has_secrets=plan.has_secrets,
        esphome_version=plan.esphome_version,
        main_existed=main_existed,
    )


def _validate_raw_bundle(raw: bytes | bytearray) -> None:
    """Reject an oversize or non-gzip bundle."""
    # Caps the compressed payload only; extract_bundle enforces the 500 MB
    # decompressed cap.
    if len(raw) > BUNDLE_MAX_TOTAL_BYTES:
        limit_mb = BUNDLE_MAX_TOTAL_BYTES // (1024 * 1024)
        raise CommandError(
            ErrorCode.INVALID_ARGS, f"Bundle exceeds the {limit_mb} MB upload limit."
        )
    if raw[:2] != b"\x1f\x8b":
        raise CommandError(
            ErrorCode.INVALID_ARGS,
            "Upload isn't a .tar.gz bundle (missing gzip header).",
        )


def _init_bundle_storage(config_dir: Path, config_filename: str) -> None:
    """Write a fresh StorageJSON sidecar from the imported config's own fields."""
    try:
        content = (config_dir / config_filename).read_text("utf-8")
    except (OSError, UnicodeDecodeError) as err:
        # Safety net only: the main config was validated as UTF-8 before
        # placement, so this is unreachable in the normal flow. Skip seeding
        # rather than persist a degraded (empty-platform) sidecar or crash
        # an import whose files already landed; the scanner derives the
        # metadata from the YAML on its next pass.
        _LOGGER.warning("Couldn't read %s to seed its sidecar (%s); skipping", config_filename, err)
        return
    friendly = read_yaml_scalar(content, ESPHOME_FRIENDLY_NAME_PATH)
    if friendly and "${" in friendly:
        friendly = None
    platform, _pio_board, _variant = parse_platform_from_yaml(content)
    init_device_storage(config_filename, configuration_stem(config_filename), friendly, platform)

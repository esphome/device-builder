"""``devices/create`` WS command body."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, NoReturn

from esphome.const import ALLOWED_NAME_CHARS
from esphome.storage_json import StorageJSON

from ...constants import is_secrets_file
from ...helpers.api import CommandError
from ...helpers.async_ import run_in_executor
from ...helpers.config_layout import refuse_nested_name_clash
from ...helpers.device_yaml import parse_platform_from_yaml
from ...helpers.hostname import default_mdns_address
from ...helpers.storage_path import resolve_storage_path
from ...helpers.uncancellable import run_to_completion
from ...helpers.yaml import write_user_yaml
from ...models import ErrorCode, WizardResponse
from ..editor import IMPORT_VALIDATE_TIMEOUT
from .helpers import (
    _HOSTNAME_MAX_LEN,
    _looks_binary,
    clean_friendly_name,
    slugify_hostname,
    write_new_file_exclusive,
)
from .mutations_yaml import PackageWarning, packages_block_span

if TYPE_CHECKING:
    from pathlib import Path

    from .controller import DevicesController

# A wifi credential of ``!secret wifi_ssid`` is a caller passing the YAML
# secret *tag* as a literal value; the field takes literals (empty means
# "use !secret refs"), so this would silently land an unquoted-looking
# tag that the generator quotes into a dead string. Match the full tag
# form (``!secret`` + whitespace + a key char) so an odd-but-real password
# like ``!secretsauce`` or a literal ``!secret `` without a key is left alone.
_SECRET_TAG_RE = re.compile(r"^\s*!secret\s+\S")

# An explicitly chosen hostname: esphome's ALLOWED_NAME_CHARS within its
# hostname length cap, minus edge hyphens (RFC 1123 labels can't start or
# end with one — resolvers may refuse the .local name). Derived from the
# upstream constant so the class can't drift (mirrors _VALID_ESPHOME_NAME_RE).
# Checked, never rewritten (see _resolve_names).
_NAME_CHARS = re.escape(ALLOWED_NAME_CHARS)
_EDGE_CHARS = re.escape(ALLOWED_NAME_CHARS.replace("-", ""))
_HOSTNAME_RE = re.compile(
    rf"[{_EDGE_CHARS}](?:[{_NAME_CHARS}]{{0,{_HOSTNAME_MAX_LEN - 2}}}[{_EDGE_CHARS}])?"
)


async def create_device(  # noqa: C901, PLR0912
    controller: DevicesController,
    *,
    name: str,
    friendly_name: str | None = None,
    board_id: str | None,
    ssid: str,
    psk: str,
    file_content: str | None,
    overwrite: bool = False,
) -> WizardResponse:
    """
    Create a new device configuration.

    With *friendly_name*, *name* is the hostname (validated, never
    rewritten); without it, *name* is the raw display label and both
    values derive from it. Three flows decided by which
    arguments are provided: *file_content* writes user-supplied YAML
    as-is; *board_id* generates from the board template; neither emits
    a minimal valid esp32 stub for the wizard's "empty configuration"
    button. Generated flows validate before write
    (``INTERNAL_ERROR`` on regression); the user-upload flow
    deliberately skips validation so an existing config from
    an older ESPHome version (with since-changed schemas) can
    still land in the editor for repair. ``board_id`` is
    persisted (as a deliberate user pick) only when explicitly
    provided; otherwise the scanner derives it from the YAML on
    each resolve against the current catalog. A filename collision
    raises ``ALREADY_EXISTS`` unless *overwrite* is set, which
    replaces the YAML in place and preserves the existing device's
    metadata (labels / comment, and its board_id unless a new
    *board_id* is explicitly provided) and StorageJSON.
    """
    name, friendly = _resolve_names(name, friendly_name)

    # ssid/psk are literal credentials only for the generated flows; the
    # file_content upload writes user YAML as-is and ignores them. Match
    # yaml_content_for_create's truthiness selection (``if file_content:``)
    # so an empty string falls through to the same template flow this guards.
    if not file_content:
        for field, value in (("ssid", ssid), ("psk", psk)):
            if value and _SECRET_TAG_RE.match(value):
                raise CommandError(
                    ErrorCode.INVALID_ARGS,
                    f"{field} must be a literal value; leave it empty to use "
                    "secrets.yaml (the generated config emits !secret wifi_ssid / wifi_password)",
                )

    filename = f"{name}.yaml"
    if is_secrets_file(filename):
        raise CommandError(ErrorCode.INVALID_ARGS, f"{filename} is reserved for secrets")

    def _probe() -> tuple[Path, bool]:
        # ``rel_path`` resolves symlinks (blocking), so it runs here, not on the loop.
        path = controller._db.settings.rel_path(filename)
        return path, path.exists()

    # Fast collision check before the (~hundreds of ms) validator
    # round-trip so a duplicate-name attempt fails on the right
    # diagnostic. ``ALREADY_EXISTS`` (not ``INVALID_ARGS``) so the
    # frontend can offer an overwrite instead of a dead-end error. The
    # write further down is the actual race-safe path; this is a UX
    # optimisation.
    config_path, file_existed = await run_in_executor(_probe)
    if file_existed and not overwrite:
        msg = f"Configuration {filename} already exists"
        raise CommandError(ErrorCode.ALREADY_EXISTS, msg)
    # Not ALREADY_EXISTS: overwriting the top-level file would not clear this clash.
    await run_in_executor(refuse_nested_name_clash, controller._db.settings.config_dir, filename)

    # Surface user-correctable failures (unknown board) as typed
    # ``INVALID_ARGS`` so the wizard can show a specific message.
    board = None
    if board_id:
        if controller._db.boards:
            board = await controller._db.boards.get_board(board_id=board_id)
        if board is None:
            msg = f"Unknown board: {board_id}"
            raise CommandError(ErrorCode.INVALID_ARGS, msg)

    yaml_content, source = await controller._yaml_content_for_create(
        name, friendly, board, file_content, ssid, psk
    )

    warning: PackageWarning | None = None
    # Validate generated YAML before write so a regression in
    # generate_device_yaml / generate_minimal_stub_yaml surfaces
    # as INTERNAL_ERROR rather than landing an unflashable YAML
    # on disk. User uploads are deliberately skipped: the upload
    # flow exists so users can bring an existing (often older)
    # config into the builder and repair it in the editor.
    if source == "user":
        # Schema validation stays off (an older-but-valid config must
        # still land for repair), but a binary blob is a different
        # failure: a .tar.gz read as text can't be opened in the editor
        # at all, so refuse it instead of writing an unparsable .yaml.
        if _looks_binary(yaml_content):
            raise CommandError(
                ErrorCode.INVALID_ARGS,
                "This doesn't look like a text YAML configuration; it "
                "contains binary data, for example a .tar.gz archive. "
                "Upload a plain-text .yaml file.",
            )
    elif source == "package":
        # A ``packages: github://...`` YAML only validates through a live
        # upstream fetch, so use the adopt contract: short budget,
        # unavailability tolerated (the compile surfaces a real fetch
        # failure later), and an upstream failure confined to the
        # ``packages:`` block keeps the config with a warning instead of
        # blaming the generator. Genuine schema errors still mean our
        # generator broke.
        verdict = await controller._validate_rewritten_yaml_or_raise(
            filename,
            yaml_content,
            action="create",
            on_failure=ErrorCode.INTERNAL_ERROR,
            tolerate_unavailable=True,
            timeout=IMPORT_VALIDATE_TIMEOUT,
            packages_span=packages_block_span(yaml_content),
        )
        warning = verdict.warning
    else:
        await controller._validate_rewritten_yaml_or_raise(
            filename,
            yaml_content,
            action="create",
            on_failure=ErrorCode.INTERNAL_ERROR,
        )

    # Only for _init_storage's platform fallback; board_id is left
    # to the scanner, which derives it on resolve (never persisted here).
    parsed_platform = ""
    if not board_id:
        parsed_platform, _pio_board, _variant = parse_platform_from_yaml(yaml_content)

    def _raise_already_exists(exc: BaseException) -> NoReturn:
        msg = f"Configuration {filename} already exists"
        raise CommandError(ErrorCode.ALREADY_EXISTS, msg) from exc

    async def _land() -> None:
        # The write lock covers the write and its history commit, so a guarded
        # save that read the old text can't interleave with an overwrite.
        async with controller._yaml_write_lock(filename):
            # Rechecked under the lock: the file may have appeared or gone since.
            overwriting = overwrite and await run_in_executor(config_path.exists)
            if overwriting:
                # Atomic in-place rewrite (stage + move) so a crash can't leave a
                # half-written config; the user explicitly confirmed the overwrite.
                await run_in_executor(write_user_yaml, config_path, yaml_content)
            else:
                await write_new_file_exclusive(
                    config_path, yaml_content, on_exists=_raise_already_exists
                )

            # Overwriting an existing device keeps its StorageJSON (build state)
            # and dashboard metadata; only a fresh device gets a new sidecar.
            if not overwriting:
                platform = str(board.esphome.platform) if board else parsed_platform
                await run_in_executor(init_device_storage, filename, name, friendly, platform)
            await controller._register_new_device(
                filename,
                f"{'Overwrite' if overwriting else 'Create'} {filename}",
                board_id=board_id,
                clear_metadata=not overwriting,
            )

    await run_to_completion(_land(), name=f"create {filename}")
    return WizardResponse(configuration=filename, warning=warning.text if warning else None)


def save_device_storage(filename: str, storage: StorageJSON) -> None:
    """Persist *storage* to *filename*'s sidecar path, creating the dir."""
    storage_path = resolve_storage_path(filename)
    storage_path.parent.mkdir(parents=True, exist_ok=True)
    storage.save(storage_path)


def init_device_storage(filename: str, name: str, friendly_name: str | None, platform: str) -> None:
    """Write a fresh StorageJSON sidecar for a newly created / imported device."""
    storage = StorageJSON(
        storage_version=1,
        name=name,
        friendly_name=friendly_name,
        comment=None,
        esphome_version=None,
        src_version=None,
        address=default_mdns_address(name),
        web_port=None,
        target_platform=platform,
        build_path=None,
        firmware_bin_path=None,
        loaded_integrations=[],
        loaded_platforms=[],
        no_mdns=False,
    )
    save_device_storage(filename, storage)


def _resolve_names(name: str, friendly_name: str | None) -> tuple[str, str]:
    """
    Resolve the (hostname, friendly) pair from the command's name args.

    With a *friendly_name* that cleans non-empty, *name* is the hostname and
    is validated, never rewritten — a silent ``slugify_hostname`` here would
    create a different name than the caller previewed. Otherwise both derive
    from *name* as the raw display label: ``clean_friendly_name`` makes it a
    valid ``esphome.friendly_name:`` and ``slugify_hostname`` yields the
    canonical lowercase-dashed hostname clamped to ESPHome's name length cap
    (mDNS / filename / ``esphome.name:`` schema).
    """
    friendly = clean_friendly_name(friendly_name) if friendly_name else ""
    if friendly:
        hostname = name.strip()
        if not hostname:
            raise CommandError(ErrorCode.INVALID_ARGS, "name is required")
        if not _HOSTNAME_RE.fullmatch(hostname):
            raise CommandError(
                ErrorCode.INVALID_ARGS,
                f"name {hostname!r} is not a valid hostname (lowercase letters, "
                f"digits, hyphens, and underscores; no leading or trailing hyphen; "
                f"at most {_HOSTNAME_MAX_LEN} chars)",
            )
        return hostname, friendly
    friendly = clean_friendly_name(name)
    if not friendly:
        raise CommandError(ErrorCode.INVALID_ARGS, "name is required")
    hostname = slugify_hostname(friendly)
    if not hostname:
        raise CommandError(
            ErrorCode.INVALID_ARGS,
            f"name {friendly!r} has no hostname-safe characters",
        )
    return hostname, friendly

"""Tests for the firmware repository and update endpoints."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from esphome_device_builder.controllers import firmware_repository as repository_module
from esphome_device_builder.controllers.firmware_repository import FirmwareRepositoryController
from esphome_device_builder.helpers.api import CommandError
from esphome_device_builder.helpers.async_ import run_in_executor
from esphome_device_builder.helpers.auth import auth_middleware
from esphome_device_builder.models import ErrorCode


def _controller(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FirmwareRepositoryController:
    settings = SimpleNamespace(config_dir=tmp_path, host="127.0.0.1")
    controller = FirmwareRepositoryController(SimpleNamespace(settings=settings))
    controller._load_index()
    binary = tmp_path / "build" / "firmware.bin"
    binary.parent.mkdir()
    binary.write_bytes(b"first firmware")
    (binary.parent / "build_info.json").write_text(
        json.dumps(
            {
                "build_time": 1760000000,
                "config_hash": 0x1234ABCD,
                "esphome_version": "2026.11.0b0",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        repository_module,
        "resolve_storage_path",
        lambda _configuration: tmp_path / "storage.json",
    )
    monkeypatch.setattr(
        repository_module.StorageJSON,
        "load",
        lambda _path: SimpleNamespace(
            firmware_bin_path=binary,
            build_path=binary.parent,
            esphome_version="2026.11.0b0",
            target_platform="ESP32S3",
            core_platform="esp32",
        ),
    )
    return controller


def _write_yaml(config_dir: Path, version: str) -> None:
    (config_dir / "garden.yaml").write_text(
        f"esphome:\n  name: garden\n  project:\n    name: example.garden\n    version: {version}\n"
        "esp32:\n  board: esp32dev\n",
        encoding="utf-8",
    )


def _write_resolution_yaml(path: Path) -> None:
    path.write_text(
        "substitutions:\n  device_id: garden\n  fw_version: 3.2.1\n"
        "esphome:\n  name: ${device_id}\n  project:\n    version: ${fw_version}\n"
        "packages:\n  metadata: !include package.yaml\n",
        encoding="utf-8",
    )


def _write_variants(build_dir: Path) -> None:
    (build_dir / "firmware.ota.bin").write_bytes(b"ota firmware")
    (build_dir / "firmware.factory.bin").write_bytes(b"factory firmware")


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("chip_family", "platform", "expected"),
    [
        ("ESP32", "esp32", "ESP32"),
        ("ESP32-C3", "esp32", "ESP32-C3"),
        ("ESP32-S3", "esp32", "ESP32-S3"),
        (None, "esp32", "UNKNOWN"),
        (None, "esp8266", "ESP8266"),
    ],
)
def test_manifest_chip_family(chip_family: str | None, platform: str, expected: str) -> None:
    record = {
        "device": "garden",
        "version": "1.0.0",
        "platform": platform,
        "chip_family": chip_family,
        "ota_bin": "garden/1.0.0.ota.bin",
        "ota_md5": "0" * 32,
    }

    manifest = repository_module._public_firmware_manifest(record, None)

    assert manifest["builds"][0]["chipFamily"] == expected


def _track_resolution_off_loop(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    loop_thread = threading.get_ident()
    resolve_under_root = repository_module.resolve_under_root
    resolved_paths: list[Path] = []

    def resolve_off_loop(target: Path, root: Path) -> Path:
        assert threading.get_ident() != loop_thread
        resolved_paths.append(target)
        return resolve_under_root(target, root)

    monkeypatch.setattr(repository_module, "resolve_under_root", resolve_off_loop)
    return resolved_paths


def _resolved_config(
    device: str, version: str | None, friendly_name: str | None = None
) -> dict[str, Any]:
    project = {"name": "example.garden"}
    if version is not None:
        project["version"] = version
    esphome: dict[str, Any] = {"name": device, "project": project}
    if friendly_name is not None:
        esphome["friendly_name"] = friendly_name
    return {"esphome": esphome}


def test_save_publish_and_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    controller = _controller(tmp_path, monkeypatch)
    _write_yaml(tmp_path, "1.0.0")
    first = controller._save_sync("garden.yaml", _resolved_config("garden", "1.0.0"))

    assert first["status"] == "saved"
    assert first["friendly_name"] == "garden"
    assert first["compiled_at"] == "2025-10-09T08:53:20+00:00"
    assert first["esphome_version"] == "2026.11.0b0"
    assert first["config_hash"] == "1234abcd"
    assert first["summary"] == ""
    assert first["release_url"] is None
    with pytest.raises(FileExistsError, match="Build date"):
        controller._save_sync("garden.yaml", _resolved_config("garden", "1.1.0"))

    build_info_path = tmp_path / "build" / "build_info.json"
    build_info = _read_json(build_info_path)
    build_info["build_time"] += 1
    build_info_path.write_text(json.dumps(build_info), encoding="utf-8")
    second = controller._save_sync("garden.yaml", _resolved_config("garden", "1.0.0"))
    assert second["compiled_at"] != first["compiled_at"]

    controller._publish_sync("garden", "1.0.0")
    with pytest.raises(FileExistsError):
        controller._save_sync("garden.yaml", _resolved_config("garden", "1.0.0"))
    build_info["build_time"] += 1
    build_info_path.write_text(json.dumps(build_info), encoding="utf-8")
    controller._save_sync("garden.yaml", _resolved_config("garden", "2.0.0"))
    controller._publish_sync("garden", "2.0.0")
    assert controller._records[("garden", "1.0.0")]["status"] == "obsolete"
    assert controller._records[("garden", "2.0.0")]["status"] == "published"

    controller._delete_sync("garden", "1.0.0")
    assert ("garden", "1.0.0") not in controller._records


def test_save_falls_back_to_build_esphome_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    monkeypatch.setattr(repository_module, "_installed_esphome_version", "2026.10.2")
    _write_yaml(tmp_path, "")
    record = controller._save_sync("garden.yaml", _resolved_config("garden", None))
    assert record["version"] == "2026.11.0b0"


@pytest.mark.parametrize(
    ("target_platform", "expected"),
    [("ESP32", "ESP32"), ("ESP32C3", "ESP32-C3"), ("ESP32S3", "ESP32-S3"), (None, "UNKNOWN")],
)
def test_save_records_compiled_chip_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_platform: str | None, expected: str
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    _write_yaml(tmp_path, "1.0.0")
    binary = tmp_path / "build" / "firmware.bin"
    monkeypatch.setattr(
        repository_module.StorageJSON,
        "load",
        lambda _path: SimpleNamespace(
            firmware_bin_path=binary,
            build_path=binary.parent,
            esphome_version="2026.11.0b0",
            target_platform=target_platform,
        ),
    )

    record = controller._save_sync("garden.yaml", _resolved_config("garden", "1.0.0"))

    assert record["chip_family"] == expected


@pytest.mark.parametrize(
    ("friendly_name", "expected"),
    [(None, "garden"), ("Garden display", "Garden display")],
)
def test_save_persists_friendly_name_with_esphome_name_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    friendly_name: str | None,
    expected: str,
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    _write_yaml(tmp_path, "1.0.0")

    record = controller._save_sync(
        "garden.yaml", _resolved_config("garden", "1.0.0", friendly_name)
    )

    assert record["esphome_name"] == "garden"
    assert record["friendly_name"] == expected


def test_same_esphome_name_in_different_yaml_files_has_separate_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    _write_yaml(tmp_path, "1.0.0")
    (tmp_path / "garden-copy.yaml").write_text(
        (tmp_path / "garden.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )

    first = controller._save_sync("garden.yaml", _resolved_config("shared-name", "1.0.0"))
    second = controller._save_sync("garden-copy.yaml", _resolved_config("shared-name", "1.0.0"))

    assert first["device"] == "garden"
    assert second["device"] == "garden-copy"
    assert set(controller._records) == {
        ("garden", "1.0.0"),
        ("garden-copy", "1.0.0"),
    }
    assert (controller.root / first["bin"]).is_file()
    assert (controller.root / second["bin"]).is_file()


@pytest.mark.asyncio
async def test_delete_configuration_without_releases_is_noop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)

    await controller.delete_configuration("missing.yaml")

    assert controller._records == {}
    assert _read_json(controller.root / "repository.json")["firmwares"] == []


@pytest.mark.asyncio
async def test_delete_configuration_removes_all_versions_and_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_variants, tmp_path / "build")
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    first = await run_in_executor(
        controller._save_sync,
        "garden.yaml",
        _resolved_config("garden", "1.0.0"),
        {"ota": "firmware.ota.bin", "factory": "firmware.factory.bin"},
    )
    build_info_path = tmp_path / "build" / "build_info.json"
    build_info = _read_json(build_info_path)
    build_info["build_time"] += 1
    build_info_path.write_text(json.dumps(build_info), encoding="utf-8")
    await run_in_executor(_write_yaml, tmp_path, "2.0.0")
    second = await run_in_executor(
        controller._save_sync,
        "garden.yaml",
        _resolved_config("garden", "2.0.0"),
        {"ota": "firmware.ota.bin", "factory": "firmware.factory.bin"},
    )
    (tmp_path / "garden-copy.yaml").write_text("esphome:\n  name: garden-copy\n", encoding="utf-8")
    other = await run_in_executor(
        controller._save_sync, "garden-copy.yaml", _resolved_config("garden-copy", "1.0.0")
    )

    await controller.delete_configuration("garden.yaml")

    assert set(controller._records) == {("garden-copy", "1.0.0")}
    for record in (first, second):
        for field in ("bin", "yaml", "ota_bin", "factory_bin"):
            artifact = record.get(field)
            if artifact:
                assert not (controller.root / artifact).exists()
    assert (controller.root / other["bin"]).is_file()
    assert _read_json(controller.root / "repository.json")["firmwares"] == [
        controller._records[("garden-copy", "1.0.0")]
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("new_friendly_name", "expected_friendly_name"),
    [(None, "Garden Display"), ("Living Room", "Living Room")],
)
async def test_rename_configuration_moves_repository_key_and_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_friendly_name: str | None,
    expected_friendly_name: str,
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_variants, tmp_path / "build")
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    record = await run_in_executor(
        controller._save_sync,
        "garden.yaml",
        _resolved_config("garden", "1.0.0", "Garden Display"),
        {"ota": "firmware.ota.bin", "factory": "firmware.factory.bin"},
    )

    await controller.rename_configuration(
        "garden.yaml",
        "living-room.yaml",
        new_esphome_name="living_room",
        new_friendly_name=new_friendly_name,
    )

    renamed = controller._records[("living-room", "1.0.0")]
    assert renamed["device"] == "living-room"
    assert renamed["esphome_name"] == "living_room"
    assert renamed["friendly_name"] == expected_friendly_name
    assert renamed["ota_bin"] == "living-room/1.0.0.ota.bin"
    assert (controller.root / renamed["ota_bin"]).read_bytes() == b"ota firmware"
    assert not (controller.root / record["ota_bin"]).exists()
    repository_index = _read_json(controller.root / "repository.json")
    assert repository_index["firmwares"][0]["device"] == "living-room"


@pytest.mark.asyncio
async def test_public_listener_stays_closed_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    monkeypatch.setattr(
        repository_module,
        "resolve_bind_host",
        lambda _host: pytest.fail("public update listener must stay closed"),
    )

    await controller.start()

    assert controller._runner is None


@pytest.mark.asyncio
async def test_public_listener_preference_starts_and_stops_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    start_listener = AsyncMock()
    monkeypatch.setattr(controller, "_start_public_listener", start_listener)

    await controller.configure_public_access(enabled=True, allow_unauthenticated=True)
    start_listener.assert_awaited_once()
    assert "firmware may contain credentials" in caplog.text

    runner = SimpleNamespace(cleanup=AsyncMock())
    controller._runner = runner
    await controller.configure_public_access(enabled=False, allow_unauthenticated=False)
    runner.cleanup.assert_awaited_once()
    assert controller._runner is None
    assert controller._allow_unauthenticated is False


@pytest.mark.asyncio
async def test_save_resolves_substitutions_and_release_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_variants, tmp_path / "build")
    await run_in_executor(_write_resolution_yaml, tmp_path / "garden.yaml")
    devices = object()
    firmware = SimpleNamespace(_validate_configuration_boundary=AsyncMock())
    firmware.get_binaries = AsyncMock(
        return_value=[
            {"type": "ota", "file": "firmware.ota.bin"},
            {"type": "factory", "file": "firmware.factory.bin"},
        ]
    )
    controller._db.devices = devices
    controller._db.firmware = firmware
    unresolved = _resolved_config("${device_id}", "${fw_version}", "${display_name}")
    resolved = _resolved_config("resolved-garden", "7.8.9", "Garden Display Name")
    monkeypatch.setattr(
        repository_module, "resolve_config", AsyncMock(return_value=(unresolved, True))
    )
    subprocess_resolve = AsyncMock(return_value=resolved)
    monkeypatch.setattr(repository_module, "resolve_config_subprocess", subprocess_resolve)

    record = await controller.save_firmware(
        configuration="garden.yaml",
        summary="Garden controller release",
        release_url="https://example.com/releases/7.8.9",
    )

    subprocess_resolve.assert_awaited_once_with(devices, tmp_path / "garden.yaml")
    assert record["device"] == "garden"
    assert record["esphome_name"] == "resolved-garden"
    assert record["friendly_name"] == "Garden Display Name"
    assert record["summary"] == "Garden controller release"
    assert record["release_url"] == "https://example.com/releases/7.8.9"
    assert record["ota_bin"] == "garden/7.8.9.ota.bin"
    assert record["factory_bin"] == "garden/7.8.9.factory.bin"


@pytest.mark.asyncio
async def test_repeated_save_keeps_factory_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_variants, tmp_path / "build")
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    firmware = SimpleNamespace(
        _validate_configuration_boundary=AsyncMock(),
        get_binaries=AsyncMock(
            return_value=[
                {"type": "ota", "file": "firmware.ota.bin"},
                {"type": "factory", "file": "firmware.factory.bin"},
            ]
        ),
    )
    controller._db.firmware = firmware
    controller._db.devices = object()
    monkeypatch.setattr(
        repository_module,
        "resolve_config",
        AsyncMock(return_value=(_resolved_config("garden", "1.0.0"), True)),
    )

    first = await controller.save_firmware(configuration="garden.yaml")
    second = await controller.save_firmware(configuration="garden.yaml")

    assert firmware.get_binaries.await_count == 2
    assert second["factory_bin"] == first["factory_bin"] == "garden/1.0.0.factory.bin"
    assert (controller.root / second["factory_bin"]).read_bytes() == b"factory firmware"

    reloaded = FirmwareRepositoryController(controller._db)
    await run_in_executor(reloaded._load_index)
    persisted = reloaded._records[("garden", "1.0.0")]
    assert persisted["factory_bin"] == second["factory_bin"]
    assert persisted["factory_md5"] == second["factory_md5"]


@pytest.mark.asyncio
async def test_public_manifest_download_and_runtime_md5(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    controller._allow_unauthenticated = True
    await run_in_executor(_write_variants, tmp_path / "build")
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    binary = tmp_path / "build" / "firmware.bin"
    monkeypatch.setattr(
        repository_module.StorageJSON,
        "load",
        lambda _path: SimpleNamespace(
            firmware_bin_path=binary,
            build_path=binary.parent,
            esphome_version="2026.11.0b0",
            target_platform="ESP32S3",
        ),
    )
    record = await run_in_executor(
        controller._save_sync,
        "garden.yaml",
        _resolved_config("garden", "1.0.0", "Garden Display Name"),
        {"ota": "firmware.ota.bin", "factory": "firmware.factory.bin"},
        "Garden release 1.0.0",
        "https://example.com/releases/1.0.0",
    )
    await run_in_executor(controller._publish_sync, "garden", "1.0.0")
    controller._records[("garden", "1.0.0")]["platform"] = "unknown"
    resolved_paths = _track_resolution_off_loop(monkeypatch)
    app = web.Application()
    app.router.add_get("/update", controller._http_update_manifest)
    app.router.add_get("/update/firmware", controller._http_firmware)
    app.router.add_get("/update/download", controller._http_download)
    app.router.add_get("/update/md5", controller._http_md5)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        manifest_response = await client.get("/update?device=garden")
        manifest = await manifest_response.json()
        assert len(resolved_paths) == 1
        assert manifest["name"] == "Garden Display Name"
        build = manifest["builds"][0]
        assert build["chipFamily"] == "ESP32-S3"
        assert build["ota"]["summary"] == "Garden release 1.0.0"
        assert build["ota"]["release_url"] == "https://example.com/releases/1.0.0"
        assert build["factory"]["summary"] == "Garden release 1.0.0"
        assert "release_url" not in manifest
        assert build["ota"]["path"] == ("/update/firmware?device=garden&version=1.0.0&type=ota")

        ota_response = await client.get("/update/firmware?device=garden&type=ota")
        assert await ota_response.read() == b"ota firmware"
        factory_response = await client.get("/update/firmware?device=garden&type=factory")
        assert await factory_response.read() == b"factory firmware"
        assert (await client.get("/update/firmware?device=garden")).status == 400
        assert (await client.get("/update/download?device=garden")).status == 400
        assert (await client.get("/update/md5?device=garden")).status == 400

        ota_path = controller.root / record["ota_bin"]
        await run_in_executor(ota_path.write_bytes, b"changed image")
        expected_md5 = hashlib.md5(b"changed image", usedforsecurity=False).hexdigest()
        md5_response = await client.get("/update/md5?device=garden&type=ota")
        assert await md5_response.text() == expected_md5
        assert md5_response.headers["Content-Disposition"] == (
            'attachment; filename="garden-1.0.0-ota.md5"'
        )

        controller._records[("garden", "1.0.0")]["status"] = "obsolete"
        obsolete_response = await client.get(
            "/update/download?device=garden&version=1.0.0&type=factory"
        )
        assert await obsolete_response.read() == b"factory firmware"
        obsolete_md5 = await client.get("/update/md5?device=garden&version=1.0.0&type=factory")
        assert await obsolete_md5.text() == record["factory_md5"]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_public_update_routes_require_allowlisted_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    monkeypatch.setattr(controller, "_start_public_listener", AsyncMock())
    await controller.start(access_enabled=True)
    await run_in_executor(_write_variants, tmp_path / "build")
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    await run_in_executor(
        controller._save_sync,
        "garden.yaml",
        _resolved_config("garden", "1.0.0"),
        {"ota": "firmware.ota.bin", "factory": "firmware.factory.bin"},
    )
    await run_in_executor(controller._publish_sync, "garden", "1.0.0")
    app = web.Application()
    app.router.add_get("/update", controller._http_update_manifest)
    app.router.add_get("/update/firmware", controller._http_firmware)
    app.router.add_get("/update/md5", controller._http_md5)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        token_entry = await controller.add_access_token(name="Living room")
        token = token_entry["token"]
        assert token_entry["last_four"] == token[-4:]
        assert "token" not in (await controller.list_access_tokens())[0]
        token_store = tmp_path / ".device-builder-firmware-allowlist.json"
        if os.name == "posix":
            assert stat.S_IMODE(token_store.stat().st_mode) == 0o600
        assert (await client.get("/update?device=garden")).status == 401
        assert (await client.get("/update?device=garden&token=invalid")).status == 401
        assert (await client.get("/update/firmware?device=garden&type=ota")).status == 401
        assert (await client.get("/update/md5?device=garden&type=ota")).status == 401
        manifest_response = await client.get(f"/update?device=garden&token={token}")
        assert manifest_response.headers["Cache-Control"] == "no-store"
        manifest = await manifest_response.json()
        download_path = manifest["builds"][0]["ota"]["path"]
        assert f"token={token}" in download_path
        protected_download = await client.get(download_path)
        assert protected_download.headers["Cache-Control"] == "no-store"
        assert await protected_download.read() == b"ota firmware"
        protected_md5 = await client.get(f"/update/md5?device=garden&type=ota&token={token}")
        assert protected_md5.headers["Cache-Control"] == "no-store"
        assert await protected_md5.text() == controller._records[("garden", "1.0.0")]["ota_md5"]

        persisted = FirmwareRepositoryController(controller._db)
        persisted._access_tokens = await run_in_executor(persisted._load_access_tokens_sync)
        assert await persisted.list_access_tokens() == await controller.list_access_tokens()
        await controller.delete_access_token(token_id=token_entry["id"])
        assert (await client.get(f"/update?device=garden&token={token}")).status == 401
    finally:
        await client.close()


def test_corrupt_firmware_allowlist_is_preserved_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    path = tmp_path / ".device-builder-firmware-allowlist.json"
    path.write_text("{invalid", encoding="utf-8")

    assert controller._load_access_tokens_sync() == {}
    assert not path.exists()
    assert path.with_name(path.name + ".corrupt").exists()


def test_malformed_firmware_token_entries_are_logged_without_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    path = tmp_path / ".device-builder-firmware-allowlist.json"
    valid_id = "valid-id"
    secret_digest = "a" * 64
    path.write_text(
        json.dumps(
            {
                "tokens": {
                    valid_id: {"id": valid_id, "name": "Sensor", "digest": secret_digest},
                    "malformed-id": {"id": "wrong-id", "digest": "not-a-digest"},
                }
            }
        ),
        encoding="utf-8",
    )

    tokens = controller._load_access_tokens_sync()

    assert set(tokens) == {valid_id}
    assert "Ignoring 1 malformed firmware token entries" in caplog.text
    assert valid_id not in caplog.text
    assert secret_digest not in caplog.text


@pytest.mark.asyncio
async def test_repository_json_is_authoritative_version_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_variants, tmp_path / "build")
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    await run_in_executor(
        controller._save_sync,
        "garden.yaml",
        _resolved_config("garden", "1.0.0", "Garden Display Name"),
        {"ota": "firmware.ota.bin", "factory": "firmware.factory.bin"},
        "Release one",
        None,
    )
    await run_in_executor(controller._publish_sync, "garden", "1.0.0")
    repository_index = await run_in_executor(_read_json, controller.root / "repository.json")
    assert repository_index["firmwares"][0]["device"] == "garden"
    assert repository_index["firmwares"][0]["version"] == "1.0.0"
    assert repository_index["firmwares"][0]["summary"] == "Release one"
    assert not (controller.root / "garden.json").exists()


@pytest.mark.asyncio
async def test_internal_download_route_serves_repository_artifacts_with_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_variants, tmp_path / "build")
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    record = await run_in_executor(
        controller._save_sync,
        "garden.yaml",
        _resolved_config("garden", "1.0.0"),
        {"ota": "firmware.ota.bin", "factory": "firmware.factory.bin"},
        "Release one",
        None,
    )
    settings = SimpleNamespace(
        using_password=True,
        check_password=lambda username, password: username == "admin" and password == "test-pass",
    )
    auth = SimpleNamespace(
        rate_limiter=SimpleNamespace(
            remaining_lockout=lambda _ip: 0,
            clear=lambda _ip: None,
            record_failure=lambda _ip: None,
        )
    )
    app = web.Application(middlewares=[auth_middleware])
    app["device_builder"] = SimpleNamespace(
        settings=settings, auth=auth, firmware_repository=controller
    )
    app.router.add_get(
        "/api/firmware_repository/download", repository_module.http_repository_download
    )
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        url = "/api/firmware_repository/download?device=garden&version=1.0.0&file=factory"
        assert (await client.get(url)).status == 401
        authorization = "Basic " + base64.b64encode(b"admin:test-pass").decode("ascii")
        response = await client.get(url, headers={"Authorization": authorization})
        assert await response.read() == b"factory firmware"
        for artifact_type in ("ota", "factory"):
            checksum_url = (
                "/api/firmware_repository/download?device=garden&version=1.0.0"
                f"&file={artifact_type}-md5"
            )
            assert (await client.get(checksum_url)).status == 401
            checksum = await client.get(checksum_url, headers={"Authorization": authorization})
            assert await checksum.text() == record[f"{artifact_type}_md5"]
            assert checksum.headers["Content-Type"].startswith("text/plain")
            assert checksum.headers["Content-Disposition"] == (
                f'attachment; filename="garden-1.0.0-{artifact_type}.md5"'
            )
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_load_index_migrates_legacy_public_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_variants, tmp_path / "build")
    await run_in_executor(_write_yaml, tmp_path, "2.0.0")
    current = await run_in_executor(
        controller._save_sync,
        "garden.yaml",
        _resolved_config("garden", "2.0.0", "Garden Display Name"),
        {"ota": "firmware.ota.bin", "factory": "firmware.factory.bin"},
        "Release two",
        None,
    )
    controller._records[("garden", "1.0.0")] = {
        "device": "garden",
        "esphome_name": "garden",
        "version": "1.0.0",
        "status": "published",
        "yaml": "garden/1.0.0.yaml",
        "bin": "garden/1.0.0.ota.bin",
        "md5": "0" * 32,
        "ota_bin": "garden/1.0.0.ota.bin",
        "ota_md5": "0" * 32,
        "compiled_at": "2026-01-01T00:00:00+00:00",
        "published_at": "2026-01-01T00:00:00+00:00",
    }
    await run_in_executor(controller._write_index)
    reloaded = FirmwareRepositoryController(controller._db)
    await run_in_executor(reloaded._load_index)
    repository_index = await run_in_executor(_read_json, reloaded.root / "repository.json")
    migrated = reloaded._records[("garden", "1.0.0")]
    assert migrated["platform"] == "esp32"
    assert migrated["friendly_name"] == "Garden Display Name"
    assert current["platform"] == "esp32"
    assert {entry["version"] for entry in repository_index["firmwares"]} == {"1.0.0", "2.0.0"}


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("device", "../bad", ValueError),
        ("version", "../bad", ValueError),
        ("status", "invalid", ValueError),
        ("yaml", "../secret.yaml", ValueError),
        ("bin", "../secret.bin", ValueError),
        ("md5", "bad", ValueError),
        ("ota_bin", "../secret.bin", ValueError),
        ("ota_md5", "bad", ValueError),
    ],
)
def test_repository_index_rejects_invalid_record(
    field: str, value: str, error: type[Exception]
) -> None:
    record = {
        "device": "garden",
        "version": "1.0.0",
        "status": "published",
        "yaml": "garden/1.0.0.yaml",
        "bin": "garden/1.0.0.bin",
        "md5": "0" * 32,
        "ota_bin": "garden/1.0.0.ota.bin",
        "ota_md5": "0" * 32,
    }
    record[field] = value

    with pytest.raises(error):
        repository_module._validate_repository_record(record)


def test_repository_index_rejects_non_mapping() -> None:
    with pytest.raises(TypeError):
        repository_module._validate_repository_record(None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (True, None), ("0", None), (10**30, None), (0, "1970-01-01T00:00:00+00:00")],
)
def test_format_build_time_invalid_and_valid_values(value: Any, expected: str | None) -> None:
    assert repository_module._format_build_time(value) == expected


def test_read_build_info_handles_missing_and_invalid_files(tmp_path: Path) -> None:
    assert repository_module._read_build_info(None) == {}
    assert repository_module._read_build_info(tmp_path) == {}
    path = tmp_path / "build_info.json"
    path.write_text("{invalid", encoding="utf-8")
    assert repository_module._read_build_info(tmp_path) == {}
    path.write_text("[]", encoding="utf-8")
    assert repository_module._read_build_info(tmp_path) == {}


@pytest.mark.parametrize("method", ["publish_firmware", "delete_firmware"])
@pytest.mark.parametrize(
    ("device", "version", "exception", "expected"),
    [
        ("../bad", "1", None, ErrorCode.INVALID_ARGS),
        ("garden", "1", KeyError(), ErrorCode.NOT_FOUND),
        ("garden", "1", OSError(), ErrorCode.INTERNAL_ERROR),
    ],
)
async def test_repository_mutation_command_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    device: str,
    version: str,
    exception: Exception | None,
    expected: ErrorCode,
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    if exception is not None:
        sync_method = "_publish_sync" if method == "publish_firmware" else "_delete_sync"
        monkeypatch.setattr(controller, sync_method, lambda *_: (_ for _ in ()).throw(exception))

    with pytest.raises(CommandError) as excinfo:
        await getattr(controller, method)(device=device, version=version)

    assert excinfo.value.code == expected


async def test_public_routes_reject_invalid_or_missing_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    controller._allow_unauthenticated = True
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    await run_in_executor(controller._save_sync, "garden.yaml", _resolved_config("garden", "1.0.0"))
    await run_in_executor(controller._publish_sync, "garden", "1.0.0")
    app = web.Application()
    app.router.add_get("/update", controller._http_update_manifest)
    app.router.add_get("/update/firmware", controller._http_firmware)
    app.router.add_get("/update/md5", controller._http_md5)
    app.router.add_get("/internal", controller._http_repository_download)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        for path in (
            "/update?device=..",
            "/update?device=garden&type=invalid",
            "/update/firmware?device=..&type=ota",
            "/update/md5?device=..&type=ota",
            "/internal?device=..&version=1&file=bin",
            "/internal?device=garden&version=1&file=invalid",
        ):
            assert (await client.get(path)).status == 400
        for path in (
            "/update?device=missing",
            "/update?device=garden&type=factory",
            "/update/firmware?device=missing&type=ota",
            "/update/firmware?device=garden&type=factory",
            "/update/md5?device=missing&type=ota",
            "/update/md5?device=garden&type=factory",
            "/internal?device=missing&version=1&file=bin",
            "/internal?device=garden&version=1.0.0&file=factory",
        ):
            assert (await client.get(path)).status == 404
        assert await (await client.get("/internal?device=garden&version=1.0.0&file=md5")).text()
        assert await (await client.get("/update/firmware?device=garden&type=ota")).read() == (
            b"first firmware"
        )
        assert (await client.get("/update/md5?device=garden&type=ota")).status == 200
        await run_in_executor((controller.root / "garden/1.0.0.bin").unlink)
        assert (await client.get("/update/firmware?device=garden&type=ota")).status == 404
        assert (await client.get("/update/md5?device=garden&type=ota")).status == 404
        assert (await client.get("/internal?device=garden&version=1.0.0&file=bin")).status == 404
    finally:
        await client.close()


@pytest.mark.parametrize("fail_bind", [False, True])
async def test_public_listener_bind_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_bind: bool
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    runner = MagicMock(setup=AsyncMock(), cleanup=AsyncMock())
    site = MagicMock(start=AsyncMock(side_effect=OSError("bind") if fail_bind else None))
    monkeypatch.setattr(repository_module.web, "AppRunner", lambda *args, **kwargs: runner)
    monkeypatch.setattr(repository_module.web, "TCPSite", lambda *args, **kwargs: site)
    monkeypatch.setattr(repository_module, "resolve_bind_host", lambda _: ["127.0.0.1"])

    if fail_bind:
        with pytest.raises(OSError, match="bind"):
            await controller.configure_public_access(enabled=True, allow_unauthenticated=False)
        runner.cleanup.assert_awaited_once()
        assert controller._runner is None
    else:
        await controller.configure_public_access(enabled=True, allow_unauthenticated=False)
        await controller.configure_public_access(enabled=True, allow_unauthenticated=False)
        assert controller.index_loaded
        assert controller._runner is runner
        site.start.assert_awaited_once()
        await controller.stop()
        runner.cleanup.assert_awaited_once()


@pytest.mark.parametrize(
    ("config", "error"),
    [
        ({}, "Resolved YAML"),
        ({"esphome": {}}, "YAML must define"),
        ({"esphome": {"name": "garden", "project": {"version": 2}}}, "project.version"),
    ],
)
def test_save_rejects_invalid_resolved_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], error: str
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    _write_yaml(tmp_path, "1.0.0")
    with pytest.raises(TypeError, match=error):
        controller._save_sync("garden.yaml", config)


@pytest.mark.parametrize("missing_storage", [True, False])
def test_save_rejects_missing_compiled_firmware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_storage: bool
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    _write_yaml(tmp_path, "1.0.0")
    storage = None if missing_storage else SimpleNamespace(firmware_bin_path=tmp_path / "missing")
    monkeypatch.setattr(repository_module.StorageJSON, "load", lambda _: storage)
    with pytest.raises(ValueError, match="firmware"):
        controller._save_sync("garden.yaml", _resolved_config("garden", "1.0.0"))


def test_save_missing_build_metadata_and_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    _write_yaml(tmp_path, "1.0.0")
    (tmp_path / "build" / "build_info.json").unlink()
    record = controller._save_sync("garden.yaml", _resolved_config("garden", "1.0.0"))
    assert record["esphome_version"] == "2026.11.0b0"
    assert record["config_hash"] is None
    assert record["compiled_at"] is None
    with pytest.raises(ValueError, match="Compiled ota firmware"):
        controller._save_sync(
            "garden.yaml", _resolved_config("garden", "2.0.0"), {"ota": "missing.bin"}
        )


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (FileExistsError(), ErrorCode.ALREADY_EXISTS),
        (OSError("disk"), ErrorCode.INTERNAL_ERROR),
        (ValueError(), ErrorCode.INVALID_ARGS),
    ],
)
async def test_save_command_maps_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, code: ErrorCode
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    controller._db.firmware = SimpleNamespace(
        _validate_configuration_boundary=AsyncMock(), get_binaries=AsyncMock(return_value=[])
    )
    controller._db.devices = object()
    monkeypatch.setattr(
        repository_module,
        "resolve_config",
        AsyncMock(return_value=(_resolved_config("garden", "1"), True)),
    )
    monkeypatch.setattr(controller, "_save_sync", MagicMock(side_effect=error))
    with pytest.raises(CommandError) as excinfo:
        await controller.save_firmware(configuration="garden.yaml")
    assert excinfo.value.code == code


async def test_save_command_rejects_unresolved_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    controller._db.firmware = SimpleNamespace(_validate_configuration_boundary=AsyncMock())
    controller._db.devices = object()
    monkeypatch.setattr(repository_module, "resolve_config", AsyncMock(return_value=(None, False)))
    with pytest.raises(CommandError) as excinfo:
        await controller.save_firmware(configuration="garden.yaml")
    assert excinfo.value.code == ErrorCode.UNAVAILABLE


async def test_token_input_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    for name in ("", " " * 3, "a" * 81):
        with pytest.raises(ValueError, match="name must contain"):
            await controller.add_access_token(name=name)
    with pytest.raises(ValueError, match="token_id is required"):
        await controller.delete_access_token(token_id="")
    with pytest.raises(KeyError):
        await controller.delete_access_token(token_id="missing")


async def test_token_authorization_does_not_wait_for_repository_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    token = (await controller.add_access_token(name="Sensor"))["token"]
    async with controller._lock:
        request = SimpleNamespace(query={"token": token})
        assert await asyncio.wait_for(controller._authorize_public_request(request), 1) == token
        request = SimpleNamespace(query={"token": "invalid"})
        with pytest.raises(web.HTTPUnauthorized):
            await asyncio.wait_for(controller._authorize_public_request(request), 1)


async def test_concurrent_token_mutations_are_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    tokens = await asyncio.gather(
        *(controller.add_access_token(name=f"Device {index}") for index in range(5))
    )
    await asyncio.gather(
        *(controller.delete_access_token(token_id=token["id"]) for token in tokens[:2])
    )
    persisted = await run_in_executor(controller._load_access_tokens_sync)
    assert set(persisted) == {token["id"] for token in tokens[2:]}
    assert set(persisted) == {entry["id"] for entry in await controller.list_access_tokens()}


@pytest.mark.parametrize("delete", [False, True])
async def test_failed_token_write_keeps_previous_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delete: bool
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    entry = await controller.add_access_token(name="Sensor")
    monkeypatch.setattr(
        controller, "_write_access_tokens_sync", MagicMock(side_effect=OSError("disk"))
    )

    with pytest.raises(OSError, match="disk"):
        if delete:
            await controller.delete_access_token(token_id=entry["id"])
        else:
            await controller.add_access_token(name="Another")

    request = SimpleNamespace(query={"token": entry["token"]})
    assert await controller._authorize_public_request(request) == entry["token"]
    assert [item["id"] for item in await controller.list_access_tokens()] == [entry["id"]]
    assert set(await run_in_executor(controller._load_access_tokens_sync)) == {entry["id"]}


async def test_rename_rolls_back_after_index_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    record = await run_in_executor(
        controller._save_sync, "garden.yaml", _resolved_config("garden", "1.0.0")
    )
    monkeypatch.setattr(controller, "_write_index", MagicMock(side_effect=OSError("disk")))
    with pytest.raises(OSError, match="disk"):
        await controller.rename_configuration("garden.yaml", "new.yaml")
    assert controller._records[("garden", "1.0.0")] == record
    assert (controller.root / record["bin"]).exists()
    assert not (controller.root / "new/1.0.0.bin").exists()


async def test_list_missing_mutations_and_empty_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    assert await controller.list_firmwares() == []
    for operation in (controller.publish_firmware, controller.delete_firmware):
        with pytest.raises(CommandError) as excinfo:
            await operation(device="missing", version="1.0.0")
        assert excinfo.value.code == ErrorCode.NOT_FOUND
    await controller.rename_configuration("missing.yaml", "new.yaml")
    assert await controller.list_firmwares() == []


def test_legacy_metadata_recovers_platform_from_yaml(tmp_path: Path) -> None:
    yaml_path = tmp_path / "garden/1.yaml"
    yaml_path.parent.mkdir()
    yaml_path.write_text("esp8266:\n  board: nodemcuv2\n", encoding="utf-8")
    record = {"device": "garden", "yaml": "garden/1.yaml"}
    assert repository_module._migrate_legacy_repository_metadata(
        tmp_path, {("garden", "1"): record}
    )
    assert record["platform"] == "esp8266"


async def test_rename_rejects_existing_repository_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    await run_in_executor(controller._save_sync, "garden.yaml", _resolved_config("garden", "1.0.0"))
    await run_in_executor((tmp_path / "other.yaml").write_text, "esphome:\n  name: other\n")
    await run_in_executor(controller._save_sync, "other.yaml", _resolved_config("other", "1.0.0"))
    with pytest.raises(FileExistsError):
        await controller.rename_configuration("garden.yaml", "other.yaml")
    assert set(controller._records) == {("garden", "1.0.0"), ("other", "1.0.0")}


def test_move_repository_files_collision_and_partial_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = tmp_path / "old/first"
    second = tmp_path / "old/second"
    first.parent.mkdir()
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")
    first_dest = tmp_path / "new/first"
    second_dest = tmp_path / "new/second"
    first_dest.parent.mkdir()
    first_dest.write_text("occupied", encoding="utf-8")
    with pytest.raises(FileExistsError):
        repository_module._move_repository_files({first: first_dest})
    first_dest.unlink()
    replace = Path.replace

    def fail_second(path: Path, target: Path) -> Path:
        if path == second:
            raise OSError("move failed")
        return replace(path, target)

    monkeypatch.setattr(Path, "replace", fail_second)
    with pytest.raises(OSError, match="move failed"):
        repository_module._move_repository_files({first: first_dest, second: second_dest})
    assert first.read_text(encoding="utf-8") == "first"
    assert not first_dest.exists()
    assert repository_module._move_repository_files({tmp_path / "missing": second_dest}) == []


def test_replace_saved_version_removes_old_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    _write_yaml(tmp_path, "1.0.0")
    _write_variants(tmp_path / "build")
    first = controller._save_sync(
        "garden.yaml", _resolved_config("garden", "1.0.0"), {"ota": "firmware.ota.bin"}
    )
    assert (controller.root / first["ota_bin"]).exists()
    controller._save_sync(
        "garden.yaml", _resolved_config("garden", "1.0.0"), {"factory": "firmware.factory.bin"}
    )
    assert not (controller.root / first["ota_bin"]).exists()


def test_legacy_manifest_uses_default_bin() -> None:
    record = {"device": "garden", "version": "1", "bin": "garden/1.bin", "md5": "0" * 32}
    manifest = repository_module._public_firmware_manifest(record, None)
    assert manifest["builds"][0]["ota"]["md5"] == "0" * 32


def test_identity_without_esphome_mapping_is_not_unresolved() -> None:
    assert not repository_module._has_unresolved_repository_identity({"esphome": "invalid"})


def test_corrupt_token_store_logs_preservation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    controller = _controller(tmp_path, monkeypatch)
    path = tmp_path / ".device-builder-firmware-allowlist.json"
    path.write_text("invalid", encoding="utf-8")

    def fail_replace(_path: Path, _target: Path) -> Path:
        raise OSError("read-only")

    monkeypatch.setattr(Path, "replace", fail_replace)
    assert controller._load_access_tokens_sync() == {}
    assert path.exists()
    assert "Could not preserve invalid token allowlist" in caplog.text


async def test_internal_download_without_repository_is_unavailable() -> None:
    app = web.Application()
    app["device_builder"] = SimpleNamespace(firmware_repository=None)
    app.router.add_get("/download", repository_module.http_repository_download)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        assert (await client.get("/download")).status == 503
    finally:
        await client.close()


async def test_legacy_internal_ota_download_uses_default_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller = await run_in_executor(_controller, tmp_path, monkeypatch)
    await run_in_executor(_write_yaml, tmp_path, "1.0.0")
    await run_in_executor(controller._save_sync, "garden.yaml", _resolved_config("garden", "1.0.0"))
    app = web.Application()
    app.router.add_get("/download", controller._http_repository_download)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        response = await client.get("/download?device=garden&version=1.0.0&file=ota")
        assert await response.read() == b"first firmware"
        checksum = await client.get("/download?device=garden&version=1.0.0&file=ota-md5")
        expected = hashlib.md5(b"first firmware", usedforsecurity=False).hexdigest()
        assert await checksum.text() == expected
        factory = await client.get("/download?device=garden&version=1.0.0&file=factory-md5")
        assert factory.status == 404
    finally:
        await client.close()

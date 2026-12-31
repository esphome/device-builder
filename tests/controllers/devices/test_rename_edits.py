"""Edits saved under a device's old name while, or after, a rename flashes it."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from esphome_device_builder.controllers._device_scanner import ScanChange
from esphome_device_builder.controllers.devices import DevicesController
from esphome_device_builder.controllers.firmware import rename_flow
from esphome_device_builder.controllers.firmware._state import FirmwareState
from esphome_device_builder.helpers.api import CommandError
from esphome_device_builder.helpers.text import text_hash
from esphome_device_builder.helpers.uncancellable import quiesce_uncancellable
from esphome_device_builder.models import ErrorCode, FirmwareJob, JobStatus, JobType
from tests.conftest import make_device

from .conftest import MakeControllerFactory

_OLD = "esphome:\n  name: kitchen\n  friendly_name: Kitchen\n"
_NEW = "esphome:\n  name: livingroom\n  friendly_name: Living Room\n"


def _rename_tail(old_yaml_hash: str = text_hash(_OLD)) -> FirmwareJob:
    return FirmwareJob(
        job_id="tail1",
        configuration="kitchen.yaml",
        job_type=JobType.RENAME,
        status=JobStatus.RUNNING,
        depends_on="head1",
        new_name="livingroom",
        new_friendly_name="Living Room",
        old_friendly_name="Kitchen",
        old_yaml_hash=old_yaml_hash,
        new_yaml_hash=text_hash(_NEW),
    )


def _stage_rename(controller: DevicesController, staged: dict[str, str] | None = None) -> None:
    staged = staged or {"livingroom.yaml": "kitchen.yaml"}
    state = FirmwareState(staged_renames=staged)
    controller._db.firmware = SimpleNamespace(_db=controller._db, state=state)
    controller._db.devices = controller


async def _finish_rename(controller: DevicesController, job: FirmwareJob) -> None:
    _stage_rename(controller)
    await rename_flow.finalize_rename_swap(controller._db.firmware, job)


async def test_swap_carries_an_edit_of_the_old_yaml_over(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    (tmp_path / "kitchen.yaml").write_text(f"{_OLD}logger:\n", encoding="utf-8")
    (tmp_path / "livingroom.yaml").write_text(_NEW, encoding="utf-8")

    with patch.object(controller, "_commit_history", AsyncMock()) as commit:
        await _finish_rename(controller, _rename_tail())

    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}logger:\n"
    assert not (tmp_path / "kitchen.yaml").exists()
    commit.assert_awaited_once_with(
        "livingroom.yaml", "Keep edits of kitchen.yaml in livingroom.yaml"
    )


@pytest.mark.parametrize(
    ("old_yaml", "old_yaml_hash"),
    [
        pytest.param(_OLD, text_hash(_OLD), id="old_yaml_unchanged"),
        pytest.param(f"{_OLD}api:\n", text_hash(_OLD), id="same_edit_in_both"),
        pytest.param(None, text_hash(_OLD), id="old_yaml_gone"),
    ],
)
async def test_swap_keeps_the_new_yaml_when_no_edit_of_the_old_one_is_known(
    tmp_path: Path,
    make_controller: MakeControllerFactory,
    caplog: pytest.LogCaptureFixture,
    old_yaml: str | None,
    old_yaml_hash: str,
) -> None:
    controller = make_controller(tmp_path)
    if old_yaml is not None:
        (tmp_path / "kitchen.yaml").write_text(old_yaml, encoding="utf-8")
    (tmp_path / "livingroom.yaml").write_text(f"{_NEW}api:\n", encoding="utf-8")

    with patch.object(controller, "_commit_history", AsyncMock()) as commit:
        await _finish_rename(controller, _rename_tail(old_yaml_hash))

    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}api:\n"
    assert not (tmp_path / "kitchen.yaml").exists()
    commit.assert_not_awaited()
    assert "could not be removed" not in caplog.text


@pytest.mark.parametrize(
    ("old_yaml_hash", "new_yaml"),
    [
        pytest.param(text_hash(_OLD), f"{_NEW}api:\n", id="both_edited"),
        pytest.param("", _NEW, id="job_of_an_older_version"),
    ],
)
async def test_swap_keeps_both_yamls_when_one_would_overwrite_the_other(
    tmp_path: Path, make_controller: MakeControllerFactory, old_yaml_hash: str, new_yaml: str
) -> None:
    controller = make_controller(tmp_path)
    (tmp_path / "kitchen.yaml").write_text(f"{_OLD}logger:\n", encoding="utf-8")
    (tmp_path / "livingroom.yaml").write_text(new_yaml, encoding="utf-8")
    job = replace(_rename_tail(old_yaml_hash), new_yaml_hash=old_yaml_hash and text_hash(_NEW))

    await _finish_rename(controller, job)

    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == f"{_OLD}logger:\n"
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == new_yaml


@pytest.mark.parametrize(
    "edited",
    [
        pytest.param("packages:\n  base: !include base.yaml\n", id="name_in_a_package"),
        pytest.param(
            "substitutions:\n  id: Kitchen\nesphome:\n  name: ${id}\n  friendly_name: ${id}\n",
            id="one_substitution_for_both_names",
        ),
    ],
)
async def test_an_old_yaml_the_rename_cannot_be_applied_to_stays_a_device_of_its_own(
    tmp_path: Path, make_controller: MakeControllerFactory, edited: str
) -> None:
    controller = make_controller(tmp_path)
    (tmp_path / "kitchen.yaml").write_text(edited, encoding="utf-8")
    (tmp_path / "livingroom.yaml").write_text(_NEW, encoding="utf-8")

    await _finish_rename(controller, _rename_tail())
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == edited

    await controller.update_config(configuration="kitchen.yaml", content=f"{edited}api:\n")
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == f"{edited}api:\n"
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == _NEW


async def test_saves_before_during_and_after_the_swap_end_up_in_the_renamed_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    (tmp_path / "kitchen.yaml").write_text(_OLD, encoding="utf-8")
    (tmp_path / "livingroom.yaml").write_text(_NEW, encoding="utf-8")
    _stage_rename(controller)

    await controller.update_config(configuration="kitchen.yaml", content=f"{_OLD}wifi:\n")
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == f"{_OLD}wifi:\n"
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == _NEW

    async with controller.rename_swap(_rename_tail()):
        assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}wifi:\n"
        save = asyncio.create_task(
            controller.update_config(configuration="kitchen.yaml", content=f"{_OLD}logger:\n")
        )
        await asyncio.wait({save}, timeout=0.1)
        assert not save.done()
        (tmp_path / "kitchen.yaml").unlink()
    await save
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}logger:\n"

    controller._db.firmware = None
    await controller.update_config(configuration="kitchen.yaml", content=f"{_OLD}api:\n")
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}api:\n"
    assert not (tmp_path / "kitchen.yaml").exists()


async def test_a_friendly_name_edited_during_or_after_the_rename_is_kept(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    renamed = tmp_path / "livingroom.yaml"
    (tmp_path / "kitchen.yaml").write_text(_OLD.replace("Kitchen", "Hall"), encoding="utf-8")
    renamed.write_text(_NEW, encoding="utf-8")

    await _finish_rename(controller, _rename_tail())
    assert renamed.read_text(encoding="utf-8") == _NEW.replace("Living Room", "Hall")

    late = _OLD.replace("Kitchen", "Attic")
    await controller.update_config(configuration="kitchen.yaml", content=late)
    assert renamed.read_text(encoding="utf-8") == _NEW.replace("Living Room", "Attic")


async def test_a_save_cancelled_during_the_swap_still_reaches_the_renamed_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    """Closing the page or stopping the dashboard cancels a save that waits for the swap."""
    controller = make_controller(tmp_path)
    (tmp_path / "kitchen.yaml").write_text(_OLD, encoding="utf-8")
    (tmp_path / "livingroom.yaml").write_text(_NEW, encoding="utf-8")
    _stage_rename(controller)

    async with controller.rename_swap(_rename_tail()):
        save = asyncio.create_task(
            controller.update_config(configuration="kitchen.yaml", content=f"{_OLD}logger:\n")
        )
        await asyncio.wait({save}, timeout=0.1)
        save.cancel()
        with pytest.raises(asyncio.CancelledError):
            await save
        (tmp_path / "kitchen.yaml").unlink()
    await quiesce_uncancellable(timeout=5)

    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}logger:\n"


async def test_a_save_under_another_spelling_reaches_the_renamed_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    controller.state.renamed["kitchen.yaml"] = _rename_tail()
    (tmp_path / "livingroom.yaml").write_text(_NEW, encoding="utf-8")

    await controller.update_config(configuration="./kitchen.yaml", content=f"{_OLD}api:\n")

    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}api:\n"
    assert not (tmp_path / "kitchen.yaml").exists()


async def test_a_guarded_save_reaches_the_renamed_yaml_only_while_it_is_unchanged(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    controller.state.renamed["kitchen.yaml"] = _rename_tail()
    (tmp_path / "livingroom.yaml").write_text(_NEW, encoding="utf-8")

    await controller.update_config(
        configuration="kitchen.yaml", content=f"{_OLD}api:\n", expected=_OLD
    )
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}api:\n"

    with pytest.raises(CommandError) as err:
        await controller.update_config(
            configuration="kitchen.yaml", content=f"{_OLD}logger:\n", expected=_OLD
        )
    assert err.value.code is ErrorCode.PRECONDITION_FAILED
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}api:\n"


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [
        pytest.param("Living Room", "Den", "Den", id="set_twice"),
        pytest.param("Living Room", None, "Living Room", id="set_first"),
        pytest.param(None, "Den", "Den", id="set_last"),
    ],
)
async def test_a_save_under_the_first_name_follows_a_second_rename(
    tmp_path: Path,
    make_controller: MakeControllerFactory,
    first: str | None,
    second: str | None,
    expected: str,
) -> None:
    controller = make_controller(tmp_path, with_state_monitor=True)
    den = tmp_path / "den.yaml"
    den.write_text("esphome:\n  name: den\n", encoding="utf-8")
    controller.state.renamed = {
        "kitchen.yaml": replace(_rename_tail(), new_friendly_name=first),
        "attic.yaml": None,
    }
    again = replace(
        _rename_tail(),
        configuration="livingroom.yaml",
        new_name="den",
        old_friendly_name="Its name after the first rename",
        new_friendly_name=second,
    )

    await _finish_rename(controller, again)
    controller._on_scan_change(ScanChange.REMOVED, make_device("livingroom"))
    await controller.update_config(configuration="kitchen.yaml", content=f"{_OLD}api:\n")

    saved = den.read_text(encoding="utf-8")
    assert saved == f"esphome:\n  name: den\n  friendly_name: {expected}\napi:\n"
    assert controller.state.renamed["attic.yaml"] is None


@pytest.mark.parametrize(
    ("other_key", "kept"),
    [
        pytest.param(None, {"livingroom": "of the device"}, id="moved"),
        pytest.param(
            "of a namesake", {"kitchen": "of the device", "livingroom": "of a namesake"}, id="both"
        ),
    ],
)
async def test_a_key_waiting_under_the_old_name_moves_to_the_new_one_when_that_is_free(
    tmp_path: Path,
    make_controller: MakeControllerFactory,
    other_key: str | None,
    kept: dict[str, str],
) -> None:
    controller = make_controller(tmp_path)
    (tmp_path / "kitchen.yaml").write_text(_OLD, encoding="utf-8")
    (tmp_path / "livingroom.yaml").write_text(_NEW, encoding="utf-8")
    controller._pending_keys.set("kitchen", "of the device")
    if other_key:
        controller._pending_keys.set("livingroom", other_key)

    with patch.object(controller, "get_by_configuration", return_value=make_device("kitchen")):
        await _finish_rename(controller, _rename_tail())

    pending = {name: controller._pending_keys.get(name) for name in ("kitchen", "livingroom")}
    assert {name: entry["key"] for name, entry in pending.items() if entry} == kept


@pytest.mark.parametrize("expected", [None, _OLD], ids=["plain", "guarded"])
async def test_a_late_save_never_lands_in_another_device_being_renamed_to_the_old_name(
    tmp_path: Path, make_controller: MakeControllerFactory, expected: str | None
) -> None:
    controller = make_controller(tmp_path)
    controller.state.renamed["kitchen.yaml"] = _rename_tail()
    (tmp_path / "livingroom.yaml").write_text(_NEW, encoding="utf-8")
    (tmp_path / "kitchen.yaml").write_text(_OLD, encoding="utf-8")
    _stage_rename(controller, {"kitchen.yaml": "porch.yaml"})

    await controller.update_config(
        configuration="kitchen.yaml", content=f"{_OLD}api:\n", expected=expected
    )

    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == _OLD
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}api:\n"


@pytest.mark.parametrize("expected", [None, _OLD], ids=["plain", "guarded"])
async def test_a_save_for_a_deleted_device_never_lands_in_one_being_renamed_to_its_name(
    tmp_path: Path, make_controller: MakeControllerFactory, expected: str | None
) -> None:
    controller = make_controller(tmp_path)
    (tmp_path / "kitchen.yaml").write_text(_OLD, encoding="utf-8")
    _stage_rename(controller, {"kitchen.yaml": "porch.yaml"})

    with pytest.raises(CommandError) as err:
        await controller.update_config(
            configuration="kitchen.yaml", content=f"{_OLD}api:\n", expected=expected
        )

    assert err.value.code is ErrorCode.NOT_FOUND
    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == _OLD


async def test_a_save_is_refused_when_the_renamed_yaml_is_gone_too(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    controller.state.renamed["kitchen.yaml"] = _rename_tail()

    with pytest.raises(CommandError) as err:
        await controller.update_config(configuration="kitchen.yaml", content=_OLD)

    assert err.value.code is ErrorCode.NOT_FOUND
    assert not list(tmp_path.glob("*.yaml"))


async def test_a_save_never_overwrites_another_device_with_the_new_name(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path, with_state_monitor=True)
    other = replace(_rename_tail(), configuration="garage.yaml", new_name="shed")
    controller.state.renamed = {"kitchen.yaml": _rename_tail(), "garage.yaml": other}

    controller._on_scan_change(ScanChange.REMOVED, make_device("livingroom"))
    (tmp_path / "livingroom.yaml").write_text(f"{_NEW}api:\n", encoding="utf-8")
    with pytest.raises(CommandError) as err:
        await controller.update_config(configuration="kitchen.yaml", content=_OLD)

    assert err.value.code is ErrorCode.NOT_FOUND
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == f"{_NEW}api:\n"
    assert controller.state.renamed["garage.yaml"] is other


async def test_a_save_refused_for_another_reason_is_not_tried_on_the_renamed_yaml(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path)
    controller.state.renamed["kitchen.yaml"] = _rename_tail()
    refusal = CommandError(ErrorCode.UNAVAILABLE, "Shutting down; nothing was written")

    with (
        patch.object(controller, "rewrite_yaml", AsyncMock(side_effect=refusal)) as rewrite,
        pytest.raises(CommandError) as err,
    ):
        await controller.update_config(configuration="kitchen.yaml", content=_OLD)

    assert err.value is refusal
    rewrite.assert_awaited_once()


async def test_a_new_device_with_the_old_name_keeps_its_own_saves(
    tmp_path: Path, make_controller: MakeControllerFactory
) -> None:
    controller = make_controller(tmp_path, with_state_monitor=True)
    controller.state.renamed["kitchen.yaml"] = _rename_tail()
    (tmp_path / "livingroom.yaml").write_text(_NEW, encoding="utf-8")

    controller._on_scan_change(ScanChange.ADDED, make_device("kitchen"))
    # The new device is deleted again while its editor is still open.
    await controller.update_config(configuration="kitchen.yaml", content=_OLD)

    assert (tmp_path / "kitchen.yaml").read_text(encoding="utf-8") == _OLD
    assert (tmp_path / "livingroom.yaml").read_text(encoding="utf-8") == _NEW

"""Pin the board catalog's per-chip ``mcu`` stamp."""

from __future__ import annotations

import pytest

from esphome_device_builder.models import Platform
from script import sync_boards


def test_generated_boards_get_their_chip(monkeypatch: pytest.MonkeyPatch) -> None:
    """A board a platform pass generates is stamped with its chip like a manifested one."""
    nrf52_boards = pytest.importorskip("esphome.components.nrf52.boards")
    table = sync_boards.board_mcus()
    nrf52 = {name.replace("/", "_"): "nrf52840" for name in nrf52_boards.BOARDS_ZEPHYR}
    monkeypatch.setattr(sync_boards, "board_mcus", lambda: {**table, "nrf52": nrf52})
    generated = [
        b
        for b in sync_boards.build_catalog().boards
        if b.esphome.platform is Platform.NRF52 and b.esphome.board in nrf52
    ]
    assert generated
    assert all(b.esphome.mcu == "nrf52840" for b in generated)

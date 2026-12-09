"""Pin the board catalog's per-chip ``mcu`` stamp."""

from __future__ import annotations

import pytest

from esphome_device_builder.models import Platform
from script import sync_boards

pytestmark = pytest.mark.xdist_group("board_sync")


def test_generated_boards_get_their_chip(monkeypatch: pytest.MonkeyPatch) -> None:
    """A board a platform pass generates is stamped with its chip like a manifested one."""
    nrf52_boards = pytest.importorskip("esphome.components.nrf52.boards")
    table = sync_boards.board_mcus()
    chips = ("nrf52832", "nrf52840")
    nrf52 = {name: chips[i % 2] for i, name in enumerate(sorted(nrf52_boards.BOARDS_ZEPHYR))}
    monkeypatch.setattr(sync_boards, "board_mcus", lambda: {**table, "nrf52": nrf52})
    generated = {
        b.esphome.board: b.esphome.mcu
        for b in sync_boards.build_catalog().boards
        if b.esphome.platform is Platform.NRF52 and b.esphome.board in nrf52
    }
    assert set(generated.values()) == set(chips)
    assert all(mcu == nrf52[board] for board, mcu in generated.items())

"""Tests for shared constants helpers."""

from __future__ import annotations

from pathlib import Path

import pytest
from esphome.const import SECRETS_FILES

from esphome_device_builder.constants import (
    SECRETS_FILE_ENV,
    SECRETS_FILENAME,
    SECRETS_FILENAMES,
    is_secrets_file,
    secrets_file_override,
)


def test_is_secrets_file_matches_by_basename() -> None:
    """is_secrets_file is True for either secrets file spelling, str or Path."""
    assert is_secrets_file(SECRETS_FILENAME)
    assert is_secrets_file("secrets.yaml")
    assert is_secrets_file(Path("/config/esphome/secrets.yaml"))
    assert is_secrets_file("SECRETS.YAML")
    assert is_secrets_file("\u017fecrets.yaml")
    assert is_secrets_file("secrets.yaml.")
    assert is_secrets_file("secrets.yaml ")
    assert not is_secrets_file("kitchen.yaml")
    assert is_secrets_file(Path("/config/secrets.yml"))
    assert not is_secrets_file("secrets.json")
    assert is_secrets_file("config\\secrets.yaml")


def test_secrets_filenames_match_esphome() -> None:
    assert set(SECRETS_FILENAMES) == set(SECRETS_FILES)


def test_secrets_file_env_matches_esphome() -> None:
    """The variable is the one esphome's ``!secret`` honours, where esphome has it."""
    yaml_util = pytest.importorskip("esphome.yaml_util")
    if not hasattr(yaml_util, "SECRETS_FILE_ENV"):
        pytest.skip("esphome predates $ESPHOME_SECRETS_FILE")
    assert yaml_util.SECRETS_FILE_ENV == SECRETS_FILE_ENV


def test_secrets_file_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unset or empty means no override; a relative path is made absolute."""
    monkeypatch.delenv(SECRETS_FILE_ENV, raising=False)
    assert secrets_file_override() is None
    monkeypatch.setenv(SECRETS_FILE_ENV, "")
    assert secrets_file_override() is None
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(SECRETS_FILE_ENV, "private/esphome.yaml")
    assert secrets_file_override() == tmp_path / "private" / "esphome.yaml"


def test_is_secrets_file_matches_the_secrets_file_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``$ESPHOME_SECRETS_FILE`` path is a secrets file whatever its name; only as a path."""
    override = tmp_path / "private" / "esphome.yaml"
    monkeypatch.delenv(SECRETS_FILE_ENV, raising=False)
    assert not is_secrets_file(str(override))
    monkeypatch.setenv(SECRETS_FILE_ENV, str(override))
    assert is_secrets_file(str(override))
    assert is_secrets_file(override)
    assert is_secrets_file(str(tmp_path / "private" / ".." / "private" / "esphome.yaml"))
    assert not is_secrets_file("esphome.yaml")  # a config-relative name stays a device
    assert not is_secrets_file(str(tmp_path / "esphome.yaml"))

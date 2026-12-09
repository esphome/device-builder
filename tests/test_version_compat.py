"""Tests for the offloader's version-match policy helpers."""

from __future__ import annotations

import pytest

from esphome_device_builder.helpers.version_compat import (
    VersionMatchPolicy,
    is_pep440_version,
    is_pinnable_version,
    is_release_version,
    major_versions_match,
    pinnable_version_key,
    release_line_at_least,
    release_line_reached,
    version_at_least,
    version_satisfies_policy,
    versions_match_exactly,
)


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        pytest.param("2026.8.0", True, id="exact_release"),
        pytest.param("2026.8.0-dev", True, id="dev"),
        pytest.param("2026.8.0b1", True, id="beta"),
        pytest.param("2026.9.1", True, id="later_month"),
        pytest.param("2027.1.0", True, id="later_year"),
        pytest.param("v2026.8.0", True, id="leading_v"),
        pytest.param("2026.7.5", False, id="earlier_month"),
        pytest.param("2025.12.0", False, id="earlier_year"),
        pytest.param("", False, id="empty"),
        pytest.param("garbage", False, id="unparseable"),
        pytest.param("2026", False, id="year_only"),
    ],
)
def test_release_line_at_least(version: str, expected: bool) -> None:
    """The ``YYYY.MM`` line compare tolerates pre/dev suffixes; unparseable is a no."""
    assert release_line_at_least(version, (2026, 8)) is expected


@pytest.mark.parametrize(
    ("version", "minimum", "expected"),
    [
        pytest.param("2026.12.0b2", "2026.12.0", True, id="beta_of_the_line"),
        pytest.param("2026.12.0-dev", "2026.12.0", True, id="dev_of_the_line"),
        pytest.param("2027.1.0", "2026.12.0", True, id="later"),
        pytest.param("2026.11.2", "2026.12.0", False, id="earlier"),
        pytest.param("2026.12.0", "soon", False, id="unparseable_minimum"),
    ],
)
def test_release_line_reached(version: str, minimum: str, expected: bool) -> None:
    assert release_line_reached(version, minimum) is expected


@pytest.mark.parametrize(
    ("version", "minimum", "expected"),
    [
        pytest.param("2026.8.0b5", "2026.8.0b5", True, id="same_beta"),
        pytest.param("2026.8.0", "2026.8.0b5", True, id="final_after_beta"),
        pytest.param("2026.9.1", "2026.8.0b5", True, id="later_release"),
        pytest.param("2026.8.0b4", "2026.8.0b5", False, id="earlier_beta"),
        pytest.param("2026.7.3", "2026.8.0b1", False, id="earlier_release"),
        pytest.param("2026.4.0", "2026.8.0b5", False, id="much_earlier"),
        pytest.param("2026.9.0-dev", "2026.8.0b5", True, id="dev_later_line"),
        pytest.param("2026.8.0-dev", "2026.8.0b5", True, id="dev_same_line"),
        pytest.param("2026.7.0-dev", "2026.8.0b5", False, id="dev_earlier_line"),
        pytest.param("2026.8.0", "2026.8", True, id="short_minimum"),
        pytest.param("2026.8.0b4+local", "2026.8.0b5", False, id="local_segment_still_orders"),
        pytest.param("2026.8.0b5+local", "2026.8.0b5", True, id="local_segment_same"),
        pytest.param("garbage", "2026.8.0", False, id="unparseable_version"),
        pytest.param("2026.8.0", "garbage", False, id="unparseable_minimum"),
    ],
)
def test_version_at_least(version: str, minimum: str, expected: bool) -> None:
    """Pinnable pairs order exactly; a dev build falls back to the release line."""
    assert version_at_least(version, minimum) is expected


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        pytest.param("2026.6.4", True, id="release"),
        pytest.param("2024.12.0", True, id="release_two_digit_month"),
        # Everything with a pre / dev / post / local / epoch segment is NOT a
        # plain release, so the provisioner won't pin it.
        pytest.param("2026.7.0-dev", False, id="dev"),
        pytest.param("2026.7.0b1", False, id="beta"),
        pytest.param("2026.7.0rc1", False, id="rc"),
        pytest.param("1.0.0.post1", False, id="post"),
        pytest.param("1.0.0+local", False, id="local"),
        pytest.param("1!2.0.0", False, id="epoch"),
        pytest.param("", False, id="empty"),
        pytest.param("not-a-version", False, id="garbage"),
    ],
)
def test_is_release_version(version: str, expected: bool) -> None:
    """Only plain dotted-numeric releases pass; pre / dev / post / local do not."""
    assert is_release_version(version) is expected


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        pytest.param("2026.6.4", True, id="release"),
        pytest.param("2026.7.0a1", True, id="alpha"),
        pytest.param("2026.7.0b2", True, id="beta"),
        pytest.param("2026.7.0rc1", True, id="rc"),
        pytest.param("2026.7.0-dev", False, id="dev"),
        pytest.param("1.0.0.post1", False, id="post"),
        pytest.param("1.0.0+local", False, id="local"),
        pytest.param("1!2.0.0", False, id="epoch"),
        pytest.param("", False, id="empty"),
        pytest.param("not-a-version", False, id="garbage"),
    ],
)
def test_is_pinnable_version(version: str, expected: bool) -> None:
    """PyPI-published shapes (release plus a/b/rc pre-releases) pass; dev / post / local do not."""
    assert is_pinnable_version(version) is expected


def test_pinnable_version_key_ordering() -> None:
    """Trailing ``.0`` normalises equal; pre-releases order a < b < rc < final."""
    key = pinnable_version_key
    assert key("2026.6") == key("2026.6.0")
    assert key("2026.6.4") < key("2026.7.0")
    assert key("2026.7.0a1") < key("2026.7.0b2")
    assert key("2026.7.0b2") < key("2026.7.0b3")
    assert key("2026.7.0b3") < key("2026.7.0rc1")
    assert key("2026.7.0rc1") < key("2026.7.0")
    assert key("2026.6.4") < key("2026.7.0b1")
    with pytest.raises(ValueError, match="not a pinnable version"):
        key("2026.7.0-dev")


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        # Real esphome shapes: release, dev, beta, rc, dev-build, epoch/post/local.
        pytest.param("2026.6.4", True, id="release"),
        pytest.param("2026.7.0-dev", True, id="dev"),
        pytest.param("2026.7.0b1", True, id="beta"),
        pytest.param("2026.7.0.dev20260629", True, id="dev_build"),
        pytest.param("1.0.0.post1", True, id="post"),
        pytest.param("1.0.0+local.1", True, id="local"),
        # Garbage / injection / whitespace: rejected so it can't reach a
        # pip install argument or the sidecar.
        pytest.param("", False, id="empty"),
        pytest.param("not-a-version", False, id="garbage"),
        pytest.param("2026.6.4; rm -rf /", False, id="shell_injection"),
        pytest.param("2026.6.4\n", False, id="trailing_newline"),
        pytest.param("$(whoami)", False, id="command_sub"),
    ],
)
def test_is_pep440_version(version: str, expected: bool) -> None:
    """Accepts well-formed PEP 440 strings; rejects garbage / injection."""
    assert is_pep440_version(version) is expected


@pytest.mark.parametrize(
    ("local", "peer", "expected"),
    [
        # Exact matches.
        pytest.param("2026.5.0", "2026.5.0", True, id="exact_match"),
        # Patch-level differences inside the same release line.
        pytest.param("2026.5.0", "2026.5.1", True, id="patch_diff"),
        pytest.param("2026.5.0b1", "2026.5.0", True, id="prerelease_suffix_on_patch"),
        pytest.param("2026.5.0-dev", "2026.5.0", True, id="dev_suffix_on_patch"),
        pytest.param("2026.5b1", "2026.5", True, id="prerelease_suffix_on_month"),
        # Cross-release drift (the case the gate fires on).
        pytest.param("2026.5.0", "2026.6.0", False, id="month_drift"),
        pytest.param("2026.5.0", "2027.5.0", False, id="year_drift"),
        pytest.param("2026.5.0-dev", "2026.6.0", False, id="dev_then_release_drift"),
        pytest.param("2026.4.5", "2026.5.0", False, id="reporter_985_skew"),
        # Empty / unknown — match so a fresh APPROVED pairing
        # isn't filtered before its first peer-link session-open.
        pytest.param("", "2026.5.0", True, id="empty_local"),
        pytest.param("2026.5.0", "", True, id="empty_peer"),
        pytest.param("", "", True, id="both_empty"),
    ],
)
def test_major_versions_match(local: str, peer: str, expected: bool) -> None:
    """Major-version match across the realistic version-string matrix."""
    assert major_versions_match(local, peer) is expected


@pytest.mark.parametrize(
    ("local", "peer", "expected"),
    [
        pytest.param("2026.5.0", "2026.5.0", True, id="exact_match"),
        # Any difference at all fails — patch and release alike.
        pytest.param("2026.5.0", "2026.5.1", False, id="patch_diff"),
        pytest.param("2026.5.0", "2026.6.0", False, id="release_drift"),
        pytest.param("2026.5.0", "2026.5.0-dev", False, id="suffix_diff"),
        # Empty-string carve-out matches ``major_versions_match`` so
        # a fresh APPROVED pairing isn't filtered before its
        # first session-open populates ``esphome_version``.
        pytest.param("", "2026.5.0", True, id="empty_local"),
        pytest.param("2026.5.0", "", True, id="empty_peer"),
        pytest.param("", "", True, id="both_empty"),
    ],
)
def test_versions_match_exactly(local: str, peer: str, expected: bool) -> None:
    """Byte-for-byte equality with the shared empty-string forgiveness."""
    assert versions_match_exactly(local, peer) is expected


@pytest.mark.parametrize(
    ("policy", "local", "peer", "expected"),
    [
        # ANY always passes.
        pytest.param(VersionMatchPolicy.ANY, "2026.5.0", "2026.6.0", True, id="any_release_drift"),
        pytest.param(VersionMatchPolicy.ANY, "2026.5.0", "2026.5.1", True, id="any_patch_drift"),
        # RELEASE delegates to ``major_versions_match``.
        pytest.param(
            VersionMatchPolicy.RELEASE, "2026.5.0", "2026.5.1", True, id="release_patch_ok"
        ),
        pytest.param(
            VersionMatchPolicy.RELEASE, "2026.5.0", "2026.6.0", False, id="release_drift_filtered"
        ),
        # EXACT delegates to ``versions_match_exactly``.
        pytest.param(VersionMatchPolicy.EXACT, "2026.5.0", "2026.5.0", True, id="exact_match"),
        pytest.param(
            VersionMatchPolicy.EXACT, "2026.5.0", "2026.5.1", False, id="exact_patch_filtered"
        ),
        # EXACT_REQUIRED matches EXACT on populated versions but
        # tightens the empty-string slack (no LOCAL fallback).
        pytest.param(
            VersionMatchPolicy.EXACT_REQUIRED,
            "2026.5.0",
            "2026.5.0",
            True,
            id="exact_required_match",
        ),
        pytest.param(
            VersionMatchPolicy.EXACT_REQUIRED,
            "2026.5.0",
            "2026.5.1",
            False,
            id="exact_required_patch_filtered",
        ),
        pytest.param(
            VersionMatchPolicy.EXACT_REQUIRED, "2026.5.0", "", False, id="exact_required_empty_peer"
        ),
        pytest.param(
            VersionMatchPolicy.EXACT_REQUIRED,
            "",
            "2026.5.0",
            False,
            id="exact_required_empty_local",
        ),
    ],
)
def test_version_satisfies_policy(
    policy: VersionMatchPolicy, local: str, peer: str, expected: bool
) -> None:
    """Per-policy dispatch matches the underlying comparator's verdict."""
    assert version_satisfies_policy(local, peer, policy) is expected


def test_version_satisfies_policy_empty_strings_pass_lax_policies() -> None:
    """Lax policies forgive missing version strings; ``EXACT_REQUIRED`` does not.

    The empty-string slack on ``major_versions_match`` /
    ``versions_match_exactly`` exists so a fresh APPROVED pairing
    isn't filtered before its first session-open populates
    ``esphome_version``. ``EXACT_REQUIRED`` opts out: no LOCAL
    safety net means an unknown peer can't be admitted.
    """
    for policy in (VersionMatchPolicy.ANY, VersionMatchPolicy.RELEASE, VersionMatchPolicy.EXACT):
        assert version_satisfies_policy("", "2026.5.0", policy) is True
        assert version_satisfies_policy("2026.5.0", "", policy) is True
    assert version_satisfies_policy("", "2026.5.0", VersionMatchPolicy.EXACT_REQUIRED) is False
    assert version_satisfies_policy("2026.5.0", "", VersionMatchPolicy.EXACT_REQUIRED) is False

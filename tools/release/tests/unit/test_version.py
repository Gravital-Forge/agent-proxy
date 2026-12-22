import re

import pytest
from fake_git import FakeGit

from release_tools.errors import ReleaseError
from release_tools.version import Version, next_version, parse_tag, previous_release

COMMIT = "c" * 40


def _merged(commit: str = COMMIT) -> tuple[str, ...]:
    return ("tag", "--list", "v*", "--merged", commit)


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("v0.8.0", Version(0, 8, 0)),
        ("v0.0.0", Version(0, 0, 0)),
        ("v1.10.200", Version(1, 10, 200)),
    ],
)
def test_a_tag_parses_to_its_three_numbers(text: str, version: Version) -> None:
    """vX.Y.Z with no leading zero parses to numbers, and prints back the same."""
    assert parse_tag(text) == version
    assert (version.tag, str(version)) == (text, text.removeprefix("v"))


@pytest.mark.parametrize(
    "text",
    [
        "",
        "0.8.0",
        "v0.8",
        "v0.8.0.1",
        "V0.8.0",
        "vv0.8.0",
        "v00.8.0",
        "v0.08.0",
        "v0.8.00",
        "v0.8.0-rc1",
        " v0.8.0",
        "v0.8.0\n",
    ],
)
def test_a_malformed_tag_is_refused(text: str) -> None:
    """Anything but vX.Y.Z with no leading zero is not a release tag."""
    with pytest.raises(
        ReleaseError,
        match=f"^{re.escape(repr(text))} is not a release tag: it does not match "
        r"vX\.Y\.Z$",
    ):
        parse_tag(text)


def test_versions_compare_as_numbers() -> None:
    """0.10.0 is above 0.9.0, though it sorts below it as text."""
    assert Version(0, 10, 0) > Version(0, 9, 0) > Version(0, 8, 12)


def test_the_previous_release_is_the_highest_reachable_tag_by_number() -> None:
    """Tags compare as numbers, and a tag that is not vX.Y.Z is left out."""
    git = FakeGit(
        {_merged(): "v0.9.0\nv0.10.0\nv0.2.1\nv0.11.0-rc1\nv00.12.0\nvnext\n"}
    )

    assert previous_release(git, COMMIT, "v0.10.1") == Version(0, 10, 0)


def test_the_tag_being_released_is_not_its_own_previous_release() -> None:
    """The tag is reachable from its own commit, so the lookup leaves it out."""
    git = FakeGit({_merged(): "v0.8.0\nv0.9.0\n"})

    assert previous_release(git, COMMIT, "v0.9.0") == Version(0, 8, 0)


@pytest.mark.parametrize("listing", ["", "v0.9.0\n", "vnext\nv0.9.0\nv1\n"])
def test_no_other_reachable_tag_is_an_error(listing: str) -> None:
    """With no vX.Y.Z tag but the tag itself, there is no previous release."""
    git = FakeGit({_merged(): listing})

    with pytest.raises(ReleaseError) as refused:
        previous_release(git, COMMIT, "v0.9.0")

    assert str(refused.value) == (
        f"no vX.Y.Z tag other than v0.9.0 is reachable from {COMMIT}"
    )


@pytest.mark.parametrize(
    ("levels", "version"),
    [
        (["patch"], Version(0, 8, 1)),
        (["patch", "patch"], Version(0, 8, 1)),
        (["minor"], Version(0, 9, 0)),
        (["patch", "minor", "patch"], Version(0, 9, 0)),
    ],
)
def test_the_next_version_follows_the_highest_level(
    levels: list[str], version: Version
) -> None:
    """Any minor fragment bumps the minor and zeroes the patch; else the patch."""
    assert next_version(Version(0, 8, 0), levels) == version


def test_the_next_patch_counts_up_from_the_previous_patch() -> None:
    """A patch release adds one to the previous release's patch."""
    assert next_version(Version(0, 8, 3), ["patch"]) == Version(0, 8, 4)


@pytest.mark.parametrize("previous", [Version(1, 0, 0), Version(2, 3, 4)])
def test_a_previous_release_at_1_0_or_above_is_refused(previous: Version) -> None:
    """Going to 1.0 is the operator's step, so the release rule stays below it."""
    with pytest.raises(ReleaseError) as refused:
        next_version(previous, ["patch"])

    assert str(refused.value) == (
        f"the previous release v{previous} is at or above v1.0.0, "
        "and the release rule holds only below 1.0"
    )

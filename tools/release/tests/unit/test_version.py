import re

import pytest
from fake_git import FakeGit

from release_tools.errors import ReleaseError
from release_tools.version import (
    Version,
    newest_tag,
    next_version,
    parse_version,
    tag_versions,
)

TAGS = ("tag", "--list", "v*")


@pytest.mark.parametrize(
    ("text", "version"),
    [
        ("0.8.0", Version(0, 8, 0)),
        ("0.0.0", Version(0, 0, 0)),
        ("1.10.200", Version(1, 10, 200)),
    ],
)
def test_a_version_parses_to_its_three_numbers(text: str, version: Version) -> None:
    """X.Y.Z with no leading zero parses to numbers, and prints back the same."""
    assert parse_version(text) == version
    assert (str(version), version.tag) == (text, f"v{text}")


@pytest.mark.parametrize(
    "text", ["", "0.8", "0.8.0.1", "v0.8.0", "00.8.0", "0.08.0", "0.8.0-rc1", " 0.8.0"]
)
def test_a_malformed_version_is_refused(text: str) -> None:
    """Anything but X.Y.Z with no leading zero is not a version."""
    with pytest.raises(ReleaseError, match=f"^{re.escape(repr(text))} is not a vers"):
        parse_version(text)


def test_versions_compare_as_numbers() -> None:
    """0.10.0 is above 0.9.0, though it sorts below it as text."""
    assert Version(0, 10, 0) > Version(0, 9, 0) > Version(0, 8, 12)


def test_the_newest_tag_is_the_highest_version_tag_by_number() -> None:
    """The newest tag compares as numbers and ignores tags that are not vX.Y.Z."""
    git = FakeGit({TAGS: "v0.9.0\nv0.10.0\nv0.2.1\nv0.11.0-rc1\nv00.12.0\nvnext\n"})

    assert newest_tag(git) == Version(0, 10, 0)


def test_no_version_tag_is_an_error() -> None:
    """A repository with no vX.Y.Z tag has no newest version."""
    git = FakeGit({TAGS: "v1\nvnext\n"})

    with pytest.raises(ReleaseError, match=r"^no tag matches v<major>\.<minor>\."):
        newest_tag(git)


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


def test_the_next_patch_counts_up_from_the_newest_patch() -> None:
    """A patch release adds one to the newest tag's patch."""
    assert next_version(Version(0, 8, 3), ["patch"]) == Version(0, 8, 4)


@pytest.mark.parametrize("newest", [Version(1, 0, 0), Version(2, 3, 4)])
def test_a_newest_version_at_1_0_or_above_is_refused(newest: Version) -> None:
    """Going to 1.0 is the operator's step, so assemble stays below it."""
    with pytest.raises(ReleaseError, match=f"^the newest version v{newest} is at or"):
        next_version(newest, ["patch"])


def test_tag_versions_lists_each_version_tag_and_nothing_else() -> None:
    """Tags that are not vX.Y.Z are left out, and no tag at all is no error."""
    assert tag_versions(FakeGit({TAGS: "v0.9.0\nvnext\nv0.10.0\n"})) == [
        Version(0, 9, 0),
        Version(0, 10, 0),
    ]
    assert tag_versions(FakeGit({TAGS: ""})) == []

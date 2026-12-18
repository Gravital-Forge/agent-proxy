import re
from collections.abc import Iterable
from dataclasses import dataclass

from release_tools.errors import ReleaseError
from release_tools.fragments import Level
from release_tools.git import Git

VERSION = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
TAG_PREFIX = "v"


@dataclass(frozen=True, order=True)
class Version:
    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        """Return the version as X.Y.Z."""
        return f"{self.major}.{self.minor}.{self.patch}"

    @property
    def tag(self) -> str:
        """The vX.Y.Z tag that names this version."""
        return f"{TAG_PREFIX}{self}"


def parse_version(text: str) -> Version:
    """Parse text, an X.Y.Z version with no leading zero.

    Raises:
        ReleaseError: text is not X.Y.Z.
    """
    match = VERSION.match(text)
    if match is None:
        raise ReleaseError(f"{text!r} is not a version: it does not match X.Y.Z")
    return Version(int(match[1]), int(match[2]), int(match[3]))


def tag_versions(git: Git) -> list[Version]:
    """Return the version each vX.Y.Z tag names, in git's listing order."""
    return [
        parse_version(tag.removeprefix(TAG_PREFIX))
        for tag in git("tag", "--list", f"{TAG_PREFIX}*").splitlines()
        if VERSION.match(tag.removeprefix(TAG_PREFIX))
    ]


def newest_tag(git: Git) -> Version:
    """Return the highest version that a vX.Y.Z tag names.

    Raises:
        ReleaseError: no tag matches vX.Y.Z.
    """
    versions = tag_versions(git)
    if not versions:
        raise ReleaseError("no tag matches v<major>.<minor>.<patch>")
    return max(versions)


def next_version(newest: Version, levels: Iterable[Level]) -> Version:
    """Return the version after newest that the fragment levels call for.

    Raises:
        ReleaseError: newest is 1.0.0 or above, since going to 1.0 is the
            operator's step.
    """
    if newest.major >= 1:
        raise ReleaseError(
            f"the newest version {newest.tag} is at or above v1.0.0, "
            "and assemble releases only below 1.0"
        )
    if "minor" in levels:
        return Version(newest.major, newest.minor + 1, 0)
    return Version(newest.major, newest.minor, newest.patch + 1)

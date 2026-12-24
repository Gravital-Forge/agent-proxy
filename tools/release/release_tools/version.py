import re
from collections.abc import Iterable
from dataclasses import dataclass

from release_tools.errors import ReleaseError
from release_tools.fragments import Level
from release_tools.git import Git

TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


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
        return f"v{self}"


def parse_tag(text: str) -> Version:
    """Parse text, a vX.Y.Z tag with no leading zero.

    Raises:
        ReleaseError: text is not vX.Y.Z.
    """
    match = TAG.fullmatch(text)
    if match is None:
        raise ReleaseError(f"{text!r} is not a release tag: it does not match vX.Y.Z")
    return Version(int(match[1]), int(match[2]), int(match[3]))


def previous_release(git: Git, commit: str, tag: str) -> Version:
    """Return the highest vX.Y.Z tag reachable from commit, leaving out tag.

    Raises:
        ReleaseError: no vX.Y.Z tag but tag is reachable from commit.
    """
    versions = [
        parse_tag(name)
        for name in git("tag", "--list", "v*", "--merged", commit).splitlines()
        if name != tag and TAG.fullmatch(name)
    ]
    if not versions:
        raise ReleaseError(f"no vX.Y.Z tag other than {tag} is reachable from {commit}")
    return max(versions)


def next_version(previous: Version, levels: Iterable[Level]) -> Version:
    """Return the version after previous that the fragment levels call for.

    Raises:
        ReleaseError: previous is 1.0.0 or above, since going to 1.0 is the
            operator's step.
    """
    if previous.major >= 1:
        raise ReleaseError(
            f"the previous release {previous.tag} is at or above v1.0.0, "
            "and the release rule holds only below 1.0"
        )
    if "minor" in levels:
        return Version(previous.major, previous.minor + 1, 0)
    return Version(previous.major, previous.minor, previous.patch + 1)

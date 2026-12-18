from collections.abc import Collection
from dataclasses import dataclass

from release_tools.changelog import CHANGELOG, first_version
from release_tools.errors import ReleaseError
from release_tools.git import Git
from release_tools.version import Version, tag_versions


@dataclass(frozen=True)
class Skip:
    """The version's release exists, so the publish workflow does nothing."""

    version: Version


@dataclass(frozen=True)
class Publish:
    """The version is published as a release of the target commit."""

    version: Version
    target: str


def publish_plan(git: Git, ref: str, releases: Collection[str]) -> Skip | Publish:
    """Decide what the publish workflow does for ref, given the existing releases.

    The target is the last commit on ref's first-parent history that changed
    CHANGELOG.md, and the version is that commit's newest changelog entry.

    Raises:
        ReleaseError: no commit changed CHANGELOG.md, its changelog names no
            version, the version's tag exists with no release, or the version
            is not above the newest vX.Y.Z tag.
    """
    target = git("log", "--first-parent", "-1", "--format=%H", ref, "--", CHANGELOG)
    target = target.strip()
    if not target:
        raise ReleaseError(
            f"no commit on {ref}'s first-parent history changed {CHANGELOG}"
        )
    version = first_version(git("cat-file", "blob", f"{target}:{CHANGELOG}"))
    if version.tag in releases:
        return Skip(version)
    if git("tag", "--list", version.tag).strip():
        raise ReleaseError(
            f"the tag {version.tag} exists with no release, "
            "so something other than the release workflow made it"
        )
    tagged = tag_versions(git)
    if tagged and version <= max(tagged):
        raise ReleaseError(
            f"the version {version.tag} is not above the newest tag "
            f"{max(tagged).tag}, so it would publish as the latest release"
        )
    return Publish(version, target)

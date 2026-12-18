import pytest
from fake_git import FakeGit

from release_tools.errors import ReleaseError
from release_tools.publish_plan import Publish, Skip, publish_plan
from release_tools.version import Version

REF = "head1"
TARGET = "a" * 40
LOG = ("log", "--first-parent", "-1", "--format=%H", REF, "--", "CHANGELOG.md")
SHOW = ("cat-file", "blob", f"{TARGET}:CHANGELOG.md")
TAG = ("tag", "--list", "v0.9.0")
TAGS = ("tag", "--list", "v*")
CHANGELOG = "# Changelog\n\n## 0.9.0\n\n- Nine.\n\n## 0.8.0\n\n- Eight.\n"


def _git(
    tags: str = "", changelog: str = CHANGELOG, all_tags: str = "v0.8.0\n"
) -> FakeGit:
    return FakeGit({LOG: f"{TARGET}\n", SHOW: changelog, TAG: tags, TAGS: all_tags})


def test_a_version_with_no_release_and_no_tag_publishes_at_the_target() -> None:
    """The target's newest version, unreleased and untagged, is published there."""
    assert publish_plan(_git(), REF, {"v0.8.0"}) == Publish(Version(0, 9, 0), TARGET)


def test_a_repository_with_no_version_tag_publishes() -> None:
    """With no vX.Y.Z tag, no newest tag stands above the version."""
    assert publish_plan(_git(all_tags=""), REF, set()) == Publish(
        Version(0, 9, 0), TARGET
    )


def test_a_version_not_above_the_newest_tag_is_an_error() -> None:
    """Publishing a version below the newest tag would make it the latest release."""
    with pytest.raises(ReleaseError) as raised:
        publish_plan(_git(all_tags="v0.8.0\nv0.10.0\n"), REF, {"v0.8.0", "v0.10.0"})

    assert str(raised.value) == (
        "the version v0.9.0 is not above the newest tag v0.10.0, "
        "so it would publish as the latest release"
    )


def test_a_version_whose_release_exists_is_skipped() -> None:
    """A release that exists is the done state, whether or not its tag shows."""
    assert publish_plan(_git(tags="v0.9.0\n"), REF, {"v0.8.0", "v0.9.0"}) == Skip(
        Version(0, 9, 0)
    )


def test_a_tag_with_no_release_is_an_error() -> None:
    """A tag the workflow did not make, with no release, stops the run."""
    with pytest.raises(ReleaseError, match=r"^the tag v0\.9\.0 exists with no release"):
        publish_plan(_git(tags="v0.9.0\n"), REF, {"v0.8.0"})


def test_no_commit_that_changed_the_changelog_is_an_error() -> None:
    """A history that never changed CHANGELOG.md has no target."""
    git = FakeGit({LOG: ""})

    with pytest.raises(
        ReleaseError,
        match=r"^no commit on head1's first-parent history changed CHANGELOG\.md$",
    ):
        publish_plan(git, REF, set())


def test_a_target_changelog_with_no_version_is_an_error() -> None:
    """A target whose CHANGELOG.md names no X.Y.Z has nothing to publish."""
    with pytest.raises(ReleaseError, match=r"^CHANGELOG\.md holds no ## X\.Y\.Z"):
        publish_plan(_git(changelog="# Changelog\n"), REF, set())

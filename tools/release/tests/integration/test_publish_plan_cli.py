from pathlib import Path

import pytest
from git_repo import Repo, release_tools


@pytest.fixture
def release_commit(repo: Repo) -> str:
    """Release 0.8.0 and tag it, merge 0.9.0's entry, and land two commits on top."""
    repo.commit({"CHANGELOG.md": "# Changelog\n\n## 0.8.0\n\n- Eight.\n"})
    repo.tag("v0.8.0")
    repo.commit({"changes/a.minor.md": "- Nine.\n"})
    changelog = "# Changelog\n\n## 0.9.0\n\n- Nine.\n\n## 0.8.0\n\n- Eight.\n"
    sha = repo.commit({"CHANGELOG.md": changelog, "changes/a.minor.md": None})
    repo.commit({"core/app.py": "x = 2\n"})
    repo.commit({"changes/b.patch.md": "- Later.\n"})
    return sha


def _publish_plan(repo: Repo, tmp_path: Path, *releases: str) -> tuple[int, str, str]:
    listing = tmp_path / "releases.txt"
    listing.write_text("".join(f"{tag}\n" for tag in releases))
    return release_tools(
        "publish-plan",
        "--repo-root",
        str(repo.root),
        "--ref",
        repo.head(),
        "--releases",
        str(listing),
    )


def test_an_unreleased_version_publishes_at_the_release_commit(
    repo: Repo, release_commit: str, tmp_path: Path
) -> None:
    """Later commits leave the target at the commit that changed the changelog."""
    assert _publish_plan(repo, tmp_path, "v0.8.0") == (
        0,
        f"publish 0.9.0 {release_commit}\n",
        "",
    )


def test_a_released_version_is_skipped(
    repo: Repo, release_commit: str, tmp_path: Path
) -> None:
    """A release that exists, with its tag, is the done state."""
    repo.tag("v0.9.0", release_commit)

    assert _publish_plan(repo, tmp_path, "v0.9.0", "v0.8.0") == (
        0,
        "skip v0.9.0\n",
        "",
    )


def test_a_tag_with_no_release_fails(
    repo: Repo, release_commit: str, tmp_path: Path
) -> None:
    """A v0.9.0 tag with no release was made by something else, so the run fails."""
    repo.tag("v0.9.0", release_commit)

    assert _publish_plan(repo, tmp_path, "v0.8.0") == (
        1,
        "",
        "the tag v0.9.0 exists with no release, "
        "so something other than the release workflow made it\n",
    )


def test_a_version_below_the_newest_tag_fails(
    repo: Repo, release_commit: str, tmp_path: Path
) -> None:
    """An entry under a newer tag would publish an older version as the latest."""
    repo.tag("v0.9.0", release_commit)
    repo.commit(
        {
            "CHANGELOG.md": "# Changelog\n\n## 0.8.1\n\n- Late.\n\n"
            "## 0.9.0\n\n- Nine.\n\n## 0.8.0\n\n- Eight.\n"
        }
    )

    assert _publish_plan(repo, tmp_path, "v0.8.0", "v0.9.0") == (
        1,
        "",
        "the version v0.8.1 is not above the newest tag v0.9.0, "
        "so it would publish as the latest release\n",
    )


def test_a_history_that_never_changed_the_changelog_fails(
    repo: Repo, tmp_path: Path
) -> None:
    """With no commit that changed CHANGELOG.md, nothing names a target."""
    code, out, err = _publish_plan(repo, tmp_path)

    assert (code, out) == (1, "")
    assert err.endswith("first-parent history changed CHANGELOG.md\n")

import subprocess
import sys

from git_repo import PACKAGE_DIR, Repo


def _check_pr(
    repo: Repo, base: str, branch: str, labels: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed arguments the test chooses
        [
            sys.executable,
            "-m",
            "release_tools",
            "check-pr",
            "--repo-root",
            str(repo.root),
            "--base",
            base,
            "--head",
            repo.head(),
            "--branch",
            branch,
            "--labels",
            labels,
        ],
        capture_output=True,
        check=False,
        cwd=PACKAGE_DIR,
        text=True,
    )


def _result(completed: subprocess.CompletedProcess[str]) -> tuple[int, str, str]:
    return (completed.returncode, completed.stdout, completed.stderr)


def test_a_shipped_change_with_an_added_fragment_passes(repo: Repo) -> None:
    """A branch that changes core/ and adds a fragment passes on the fragment."""
    base = repo.head()
    repo.branch("task/feature")
    repo.commit({"core/app.py": "x = 2\n", "changes/feature.patch.md": "- Fix x.\n"})

    assert _result(_check_pr(repo, base, "task/feature")) == (
        0,
        "ok: a fragment is added\n",
        "",
    )


def test_a_shipped_change_with_no_fragment_fails(repo: Repo) -> None:
    """A branch that changes plugins/ with no fragment and no label fails."""
    base = repo.head()
    repo.branch("task/feature")
    repo.commit({"plugins/git/run.py": "y = 1\n"})

    assert _result(_check_pr(repo, base, "task/feature")) == (
        1,
        "",
        "plugins/git/run.py is a shipped path, so the pull request adds a fragment "
        "to changes/ or carries the no-release label\n",
    )


def test_the_no_release_label_passes_a_shipped_change(repo: Repo) -> None:
    """The no-release label lets a shipped change through with no fragment."""
    base = repo.head()
    repo.branch("task/bump")
    repo.commit({"core/app.py": "x = 3\n"})

    assert _result(_check_pr(repo, base, "task/bump", "dependencies,no-release")) == (
        0,
        "ok: the no-release label is set\n",
        "",
    )


def test_the_diff_runs_from_the_merge_base(repo: Repo) -> None:
    """A shipped change on main after the branch point is not the branch's change."""
    branch_point = repo.head()
    repo.branch("task/docs")
    repo.commit({"README.md": "# docs\n"})
    repo.git("switch", "--quiet", "main")
    base = repo.commit({"core/app.py": "x = 4\n"})
    repo.git("switch", "--quiet", "task/docs")

    assert repo.git("merge-base", base, repo.head()).strip() == branch_point
    assert _result(_check_pr(repo, base, "task/docs")) == (
        0,
        "ok: no shipped path changed\n",
        "",
    )


def test_a_fragment_already_on_main_does_not_count(repo: Repo) -> None:
    """A fragment the base already holds is no fragment added by the branch."""
    base = repo.commit({"changes/old.minor.md": "- Old.\n"})
    repo.branch("task/feature")
    repo.commit({"core/app.py": "x = 5\n", "changes/old.minor.md": "- Old, edited.\n"})

    completed = _check_pr(repo, base, "task/feature")

    assert completed.returncode == 1
    assert completed.stderr.startswith("core/app.py is a shipped path")


def test_bad_entries_and_a_changelog_edit_each_fail(repo: Repo) -> None:
    """Every bad entry of changes/ and a changelog edit is one stderr line."""
    base = repo.head()
    repo.branch("task/feature")
    repo.commit(
        {
            "CHANGELOG.md": "## 0.9.0\n",
            "changes/empty.patch.md": " \n",
            "changes/feature.major.md": "- Big.\n",
            "changes/nested/x.patch.md": "- Nested.\n",
        }
    )

    assert _result(_check_pr(repo, base, "task/feature")) == (
        1,
        "",
        "changes/empty.patch.md: the body is empty\n"
        "changes/feature.major.md: the name does not match "
        "^[a-z0-9][a-z0-9-]*\\.(patch|minor)\\.md$\n"
        "changes/nested: not a regular file\n"
        "CHANGELOG.md changes only on a release/ branch\n",
    )


def test_a_release_branch_may_write_the_changelog_and_delete_fragments(
    repo: Repo,
) -> None:
    """On release/next, the changelog and the deleted fragments are allowed."""
    base = repo.commit({"core/app.py": "x = 6\n", "changes/feature.patch.md": "- X.\n"})
    repo.branch("release/next")
    repo.commit(
        {"CHANGELOG.md": "## 0.9.0\n\n- X.\n", "changes/feature.patch.md": None}
    )

    assert _result(_check_pr(repo, base, "release/next")) == (
        0,
        "ok: a release/ branch, where only the fragment rules apply\n",
        "",
    )


def test_an_unknown_base_fails_with_git_s_reason(repo: Repo) -> None:
    """A base git cannot resolve fails on one stderr line with exit 1."""
    completed = _check_pr(repo, "0" * 40, "task/feature")

    assert (completed.returncode, completed.stdout) == (1, "")
    assert completed.stderr.startswith("git diff --no-renames --name-status -z ")
    assert completed.stderr.count("\n") == 1

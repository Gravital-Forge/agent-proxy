from git_repo import Repo, release_tools


def _check_pr(repo: Repo, base: str, labels: str = "") -> tuple[int, str, str]:
    return release_tools(
        "check-pr",
        "--repo-root",
        str(repo.root),
        "--base",
        base,
        "--head",
        repo.head(),
        "--labels",
        labels,
    )


def test_a_shipped_change_with_an_added_fragment_passes(repo: Repo) -> None:
    """A branch that changes core/ and adds a fragment passes on the fragment."""
    base = repo.head()
    repo.branch("task/feature")
    repo.commit({"core/app.py": "x = 2\n", "changes/feature.patch.md": "- Fix x.\n"})

    assert _check_pr(repo, base) == (0, "ok: a fragment is added\n", "")


def test_a_shipped_change_with_no_fragment_fails(repo: Repo) -> None:
    """A branch that changes plugins/ with no fragment and no label fails."""
    base = repo.head()
    repo.branch("task/feature")
    repo.commit({"plugins/git/run.py": "y = 1\n"})

    assert _check_pr(repo, base) == (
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

    assert _check_pr(repo, base, "dependencies,no-release") == (
        0,
        "ok: the no-release label is set\n",
        "",
    )


def test_the_diff_runs_from_the_merge_base(repo: Repo) -> None:
    """A shipped change on main after the branch point is not the branch's change."""
    branch_point = repo.head()
    repo.branch("task/docs")
    repo.commit({"README.md": "# docs\n"})
    repo.switch("main")
    base = repo.commit({"core/app.py": "x = 4\n"})
    repo.switch("task/docs")

    assert repo.git("merge-base", base, repo.head()).strip() == branch_point
    assert _check_pr(repo, base) == (0, "ok: no shipped path changed\n", "")


def test_a_fragment_already_on_main_does_not_count(repo: Repo) -> None:
    """A fragment the base already holds is no fragment added by the branch."""
    base = repo.commit({"changes/old.minor.md": "- Old.\n"})
    repo.branch("task/feature")
    repo.commit({"core/app.py": "x = 5\n", "changes/old.minor.md": "- Old, edited.\n"})

    exit_code, _, err = _check_pr(repo, base)

    assert exit_code == 1
    assert err.startswith("core/app.py is a shipped path")


def test_every_bad_entry_of_changes_fails(repo: Repo) -> None:
    """Every bad entry of changes/ at the head is one stderr line."""
    base = repo.head()
    repo.branch("task/feature")
    repo.commit(
        {
            "changes/empty.patch.md": " \n",
            "changes/feature.major.md": "- Big.\n",
            "changes/nested/x.patch.md": "- Nested.\n",
        }
    )

    assert _check_pr(repo, base) == (
        1,
        "",
        "changes/empty.patch.md: the body is empty\n"
        "changes/feature.major.md: the name does not match "
        "^[a-z0-9][a-z0-9-]*\\.(patch|minor)\\.md$\n"
        "changes/nested: not a regular file\n",
    )


def test_a_bad_fragment_main_already_holds_still_fails(repo: Repo) -> None:
    """Every entry of changes/ at the head is checked, not only the changed ones."""
    base = repo.commit({"changes/Old.patch.md": "- Old.\n"})
    repo.branch("task/docs")
    repo.commit({"README.md": "# docs\n"})

    assert _check_pr(repo, base) == (
        1,
        "",
        "changes/Old.patch.md: the name does not match "
        "^[a-z0-9][a-z0-9-]*\\.(patch|minor)\\.md$\n",
    )


LINKED = (
    "- [app](core/app.py#L1), [core](core/), [readme](<./README.md>), "
    "[web](https://x.example/y), and `[code](no/such.md)`.\n"
)


def test_fragment_links_that_resolve_at_head_pass(repo: Repo) -> None:
    """A file with an anchor, a directory, and a ./ path each resolve."""
    base = repo.head()
    repo.branch("task/feature")
    repo.commit({"core/app.py": "x = 7\n", "changes/feature.patch.md": LINKED})

    assert _check_pr(repo, base) == (0, "ok: a fragment is added\n", "")


def test_a_fragment_link_that_does_not_resolve_at_head_fails(repo: Repo) -> None:
    """A link to a path the head lacks fails, one line a target."""
    base = repo.head()
    repo.branch("task/feature")
    repo.commit(
        {
            "core/app.py": "x = 8\n",
            "changes/feature.patch.md": "- [a](docs/gone.md#x) and [b](core/app.py).\n",
        }
    )

    assert _check_pr(repo, base) == (
        1,
        "",
        "changes/feature.patch.md: the link docs/gone.md#x names no file or "
        f"directory at {repo.head()}\n",
    )


def test_a_modified_fragment_has_its_links_checked(repo: Repo) -> None:
    """A fragment main holds, edited by the branch, is the branch's to keep sound."""
    base = repo.commit({"changes/old.patch.md": "- Old.\n"})
    repo.branch("task/edit")
    repo.commit({"changes/old.patch.md": "- Old, see [a](docs/gone.md).\n"})

    assert _check_pr(repo, base) == (
        1,
        "",
        "changes/old.patch.md: the link docs/gone.md names no file or directory "
        f"at {repo.head()}\n",
    )


def test_a_released_fragment_whose_link_target_is_gone_passes(repo: Repo) -> None:
    """A pull request that leaves changes/ alone is not failed by an old link."""
    repo.commit(
        {
            "docs/guide.md": "# Guide\n",
            "changes/guide.patch.md": "- The [guide](docs/guide.md).\n",
        }
    )
    repo.tag("v0.8.1")
    base = repo.commit({"docs/guide.md": None})
    repo.branch("task/docs")
    repo.commit({"README.md": "# docs\n"})

    assert _check_pr(repo, base) == (0, "ok: no shipped path changed\n", "")


def test_an_unknown_base_fails_with_git_s_reason(repo: Repo) -> None:
    """A base git cannot resolve fails on one stderr line with exit 1."""
    exit_code, out, err = _check_pr(repo, "0" * 40)

    assert (exit_code, out) == (1, "")
    assert err.startswith("git diff --no-renames --name-status -z ")
    assert err.count("\n") == 1
